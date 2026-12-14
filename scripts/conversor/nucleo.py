#!/usr/bin/env python3
"""Núcleo compartilhado do conversor de listas (Lu-a-png).

Modelo de item único para todas as fontes (catálogo JSON, M3U qualquer, Xtream),
enriquecimento compartilhado (gênero mais específico via IMDb, imagem só
conhecida/verificada, adultos separados, dedupe por URL) e utilidades de
texto. Só biblioteca padrão. Não baixa nada além do que as entradas pedem,
não testa streams.
"""

import gzip
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

GENRE_PT = {
    'Action': 'Ação', 'Adventure': 'Aventura', 'Animation': 'Animação',
    'Biography': 'Biografia', 'Comedy': 'Comédia', 'Crime': 'Crime',
    'Documentary': 'Documentário', 'Drama': 'Drama', 'Family': 'Família',
    'Fantasy': 'Fantasia', 'History': 'História', 'Horror': 'Terror',
    'Music': 'Música', 'Musical': 'Musical', 'Mystery': 'Mistério',
    'Romance': 'Romance', 'Sci-Fi': 'Ficção Científica', 'Sport': 'Esporte',
    'Thriller': 'Suspense', 'War': 'Guerra', 'Western': 'Faroeste',
    'Short': 'Curta', 'Adult': 'Adulto', 'News': 'Notícias',
    'Reality-TV': 'Reality', 'Talk-Show': 'Talk Show',
    'Game-Show': 'Game Show',
}
# Gênero mais específico primeiro (regra do Lu-a-png).
GENRE_PRIORITY = [
    'Adulto', 'Terror', 'Ficção Científica', 'Fantasia', 'Faroeste',
    'Guerra', 'Animação', 'Documentário', 'Biografia', 'História',
    'Musical', 'Música', 'Esporte', 'Reality', 'Game Show', 'Talk Show',
    'Notícias', 'Mistério', 'Suspense', 'Crime', 'Romance', 'Família',
    'Comédia', 'Aventura', 'Ação', 'Drama',
]
GENRE_RANK = {g: i for i, g in enumerate(GENRE_PRIORITY)}

# tipo -> (prefixo do grupo, tvg-type, prefixo de arquivo)
TIPOS_VOD = {
    'filme': ('Filmes', 'movie', 'Filmes'),
    'serie': ('Séries', 'series', 'Series'),
    'anime': ('Animes', 'series', 'Animes'),
    'dorama': ('Doramas', 'series', 'Doramas'),
}
TIPOS_TODOS = set(TIPOS_VOD) | {'canal', 'radio'}

YEAR_PAT = re.compile(r'[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]')
TAG_PAT = re.compile(r'\[[^\]]*\]')
QUALITY_PAT = re.compile(r'\b(4k|uhd|fhd|hd|720p|1080p|2160p)\b\s*$', re.I)
EP_PAT = re.compile(r'\bS(\d{1,2})\s*E(\d{1,3})\b', re.I)


def pick_genre(genres_en):
    pts = [GENRE_PT.get(g, g) for g in genres_en]
    ranked = [g for g in pts if g in GENRE_RANK]
    if ranked:
        return min(ranked, key=lambda g: GENRE_RANK[g])
    return pts[0] if pts else None


def normalize(s):
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace('&', ' e ')
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    return ' '.join(s.split())


def slug(s):
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^A-Za-z0-9]+', '_', s).strip('_')


def clean_list_title(name, explicit_year=None):
    """Candidatos de título normalizado + ano (mesmo método da mescla
    catálogo+M3U e do conversor_catalogo.py)."""
    year = explicit_year
    m = YEAR_PAT.search(name)
    if year is None and m:
        year = int(m.group(1))
    s = TAG_PAT.sub(' ', name)
    s = YEAR_PAT.sub(' ', s)
    s = re.sub(r'\(\s*\)', ' ', s)
    s = QUALITY_PAT.sub('', s.strip())
    cands = []
    full = normalize(s)
    if full:
        cands.append(full)
    for sep in (' – ', ' — ', ' - '):
        if sep in s:
            for part in s.split(sep):
                p = normalize(QUALITY_PAT.sub('', part.strip()))
                if p and p not in cands:
                    cands.append(p)
            break
    return cands, year


class Item:
    """Um item de lista (filme, episódio, canal ou rádio)."""
    __slots__ = ('nome', 'titulo', 'ano', 'tipo', 'temporada', 'episodio',
                 'versao', 'url', 'origem', 'logo', 'grupo', 'extras',
                 'genero', 'imdb')

    def __init__(self, nome, titulo, ano, tipo, url, origem,
                 temporada=None, episodio=None, versao=None, logo=None,
                 grupo=None, extras=()):
        self.nome = nome            # nome de exibição (EXTINF)
        self.titulo = titulo        # título base (sem SxxExx/ano/tags)
        self.ano = ano
        self.tipo = tipo            # filme|serie|anime|dorama|canal|radio
        self.temporada = temporada
        self.episodio = episodio
        self.versao = versao        # 'dub'|'leg'|None
        self.url = url              # 100% intacta
        self.origem = origem        # 'catalogo'|'m3u:<arquivo>'|'xtream'
        self.logo = logo
        self.grupo = grupo          # categoria original (canais/rádios)
        self.extras = extras        # linhas #EXTVLCOPT/#KODIPROP
        self.genero = None
        self.imdb = None

    @property
    def chave_titulo(self):
        return f"{self.tipo}|{self.titulo}|{self.ano or ''}"

    @property
    def adulto(self):
        return self.genero == 'Adulto'

    def grupo_vod(self):
        prefixo = TIPOS_VOD[self.tipo][0]
        return f"{prefixo} | {self.genero or 'Sem Gênero'}"

    def ordem(self):
        rank = 0 if (self.versao or '').lower() == 'dub' else 1
        return (normalize(self.titulo), self.temporada or 0,
                self.episodio or 0, rank, self.nome, self.url)


# ------------------------------------------------------------ imagens

class MapaImagens:
    """Imagens conhecidas/verificadas. Aceita o formato lista de
    imagens_titulos_com_imagem.json (prefixo/titulo/tconst/imagem) e
    dicts genéricos chave->url/objeto. Sem casamento = sem imagem."""

    def __init__(self, caminho=None):
        self.por_tconst = {}
        self.por_titulo_ano = {}
        self.por_titulo = {}
        self.tconst_por_titulo_ano = {}
        self.tconst_por_titulo = {}
        if caminho and Path(caminho).exists():
            self._carregar(Path(caminho))

    def _registrar(self, titulo, ano, tconst, url):
        if tconst:
            if url:
                self.por_tconst.setdefault(tconst, url)
            if titulo:
                self.tconst_por_titulo.setdefault(normalize(titulo), tconst)
                if ano:
                    self.tconst_por_titulo_ano.setdefault(
                        (normalize(titulo), int(ano)), tconst)
        if url and titulo:
            self.por_titulo.setdefault(normalize(titulo), url)
            if ano:
                self.por_titulo_ano.setdefault(
                    (normalize(titulo), int(ano)), url)

    def _carregar(self, caminho):
        dados = json.loads(caminho.read_text(encoding='utf-8'))
        if isinstance(dados, list):
            for e in dados:
                if not isinstance(e, dict):
                    continue
                titulo = e.get('titulo') or ''
                # título do mapa pode trazer "(ano)" no fim
                cands, ano = clean_list_title(titulo, e.get('ano'))
                base = titulo
                m = YEAR_PAT.search(titulo)
                if m:
                    base = YEAR_PAT.sub('', titulo).strip()
                url = e.get('imagem') or e.get('logo') or e.get('capa')
                self._registrar(base, ano, e.get('tconst'), url)
                for c in cands:
                    self._registrar(c, ano, e.get('tconst'), url)
        elif isinstance(dados, dict):
            for chave, valor in dados.items():
                url = valor if isinstance(valor, str) else None
                if isinstance(valor, dict):
                    for campo in ('imagem', 'logo', 'capa', 'url', 'poster'):
                        if isinstance(valor.get(campo), str):
                            url = valor[campo]
                            break
                    self._registrar(valor.get('titulo') or chave,
                                    valor.get('ano'),
                                    valor.get('tconst'), url)
                else:
                    if chave.startswith('tt'):
                        self._registrar(None, None, chave, url)
                    else:
                        self._registrar(chave, None, None, url)

    def tconst_de(self, titulo, ano):
        if ano and (normalize(titulo), int(ano)) in self.tconst_por_titulo_ano:
            return self.tconst_por_titulo_ano[(normalize(titulo), int(ano))]
        return self.tconst_por_titulo.get(normalize(titulo))

    def imagem_de(self, titulo, ano, tconst=None):
        if tconst and tconst in self.por_tconst:
            return self.por_tconst[tconst]
        if ano and (normalize(titulo), int(ano)) in self.por_titulo_ano:
            return self.por_titulo_ano[(normalize(titulo), int(ano))]
        return self.por_titulo.get(normalize(titulo))

    def __len__(self):
        return len(self.por_tconst) + len(self.por_titulo)


# ------------------------------------------------------- gênero / IMDb

def _passada_imdb(pendentes, tconsts_necessarios, imdb_dir):
    """Uma passada nos datasets: devolve (info_por_tconst, title_index,
    votes). pendentes: {chave: (cands, ano, kind)}."""
    needed = set()
    for cands, _ano, _kind in pendentes.values():
        needed.update(cands)
    info = {}
    title_index = defaultdict(set)
    basics = Path(imdb_dir) / 'title.basics.tsv.gz'
    with gzip.open(basics, 'rt', encoding='utf-8', errors='replace') as f:
        header = f.readline().rstrip('\n').split('\t')
        idx = {h: i for i, h in enumerate(header)}
        for line in f:
            p = line.rstrip('\n').split('\t')
            if len(p) < len(header):
                continue
            ttype = p[idx['titleType']]
            if ttype == 'movie':
                kind = 0
            elif ttype in ('tvSeries', 'tvMiniSeries'):
                kind = 1
            else:
                continue
            tc = int(p[idx['tconst']][2:])
            year_s = p[idx['startYear']]
            year = int(year_s) if year_s.isdigit() else None
            genres = p[idx['genres']]
            genres_list = [] if genres in ('\\N', '') else genres.split(',')
            casou_nome = False
            for t in (p[idx['primaryTitle']], p[idx['originalTitle']]):
                if t and t != '\\N':
                    nt = normalize(t)
                    if nt in needed:
                        title_index[nt].add(tc)
                        casou_nome = True
            if casou_nome or tc in tconsts_necessarios:
                info[tc] = (kind, year, genres_list)
    akas = Path(imdb_dir) / 'title.akas.tsv.gz'
    if akas.exists() and needed:
        with gzip.open(akas, 'rt', encoding='utf-8', errors='replace') as f:
            header = f.readline().rstrip('\n').split('\t')
            idx = {h: i for i, h in enumerate(header)}
            for line in f:
                p = line.rstrip('\n').split('\t')
                if len(p) < len(header):
                    continue
                if p[idx['region']] != 'BR' and p[idx['language']] != 'pt':
                    continue
                tc = int(p[idx['titleId']][2:])
                if tc not in info:
                    continue
                nt = normalize(p[idx['title']])
                if nt in needed:
                    title_index[nt].add(tc)
    votes = {}
    ratings = Path(imdb_dir) / 'title.ratings.tsv.gz'
    if ratings.exists() and title_index:
        with gzip.open(ratings, 'rt', encoding='utf-8', errors='replace') as f:
            f.readline()
            for line in f:
                p = line.rstrip('\n').split('\t')
                if len(p) == 3:
                    tc = int(p[0][2:])
                    if tc in info:
                        votes[tc] = int(p[2])
    return info, title_index, votes


def enriquecer(itens, mapa_imagens=None, imdb_dir=None, cache=None,
               mapa_manual=None, usar_imdb=True, log=print):
    """Preenche genero/imdb/logo dos itens VOD. Devolve estatísticas.

    Ordem do gênero: mapa manual -> cache -> tconst conhecido (mapa de
    imagens) com gênero dos datasets -> casamento IMDb por título.
    Sem casamento = 'Sem Gênero' na saída, nunca inventado.
    """
    stats = Counter()
    vod = [i for i in itens if i.tipo in TIPOS_VOD]
    unicos = {}
    for i in vod:
        unicos.setdefault(i.chave_titulo, i)
    log(f'Títulos VOD únicos: {len(unicos)}')
    generos, tconsts = {}, {}

    if mapa_manual:
        norm = {normalize(k): v for k, v in mapa_manual.items()}
        for chave, item in unicos.items():
            for cand in (f'{item.titulo}|{item.ano or ""}', item.titulo):
                valor = mapa_manual.get(cand) or norm.get(normalize(cand))
                if valor:
                    generos[chave] = GENRE_PT.get(valor, valor)
                    stats['genero_mapa_manual'] += 1
                    break

    if cache:
        for chave in unicos:
            if chave not in generos and chave in cache:
                generos[chave] = cache[chave].get('genero')
                tconsts[chave] = cache[chave].get('imdb')
                stats['genero_cache'] += 1

    # tconst conhecido pelo mapa de imagens (ainda falta o gênero dele)
    sem_genero_com_tconst = {}
    if mapa_imagens:
        for chave, item in unicos.items():
            if chave in generos and generos[chave]:
                continue
            tc = tconsts.get(chave) or mapa_imagens.tconst_de(
                item.titulo, item.ano)
            if tc:
                tconsts[chave] = tc
                sem_genero_com_tconst[chave] = int(tc[2:])

    pendentes = {}
    for chave, item in unicos.items():
        if chave not in generos:
            cands, ano = clean_list_title(item.titulo, item.ano)
            kind = 0 if item.tipo == 'filme' else 1
            pendentes[chave] = (cands, ano, kind)

    if usar_imdb and imdb_dir and (pendentes or sem_genero_com_tconst):
        basics = Path(imdb_dir) / 'title.basics.tsv.gz'
        if not basics.exists():
            log(f'Aviso: datasets IMDb não encontrados em {imdb_dir}.')
        else:
            log(f'IMDb: {len(pendentes)} títulos p/ casar, '
                f'{len(sem_genero_com_tconst)} tconsts p/ gênero...')
            info, title_index, votes = _passada_imdb(
                pendentes, set(sem_genero_com_tconst.values()), imdb_dir)
            for chave, tc in sem_genero_com_tconst.items():
                if tc in info:
                    generos[chave] = pick_genre(info[tc][2])
                    stats['genero_tconst_conhecido'] += 1
            for chave, (cands, ano, kind) in pendentes.items():
                escolhido = None
                for cand in cands:
                    tcs = [tc for tc in title_index.get(cand, ())
                           if tc in info and info[tc][0] == kind]
                    if not tcs:
                        continue
                    if ano:
                        mesmo_ano = [tc for tc in tcs if info[tc][1] == ano]
                        if mesmo_ano:
                            tcs = mesmo_ano
                    escolhido = max(tcs, key=lambda tc: (votes.get(tc, 0), -tc))
                    break
                if escolhido is not None:
                    generos[chave] = pick_genre(info[escolhido][2])
                    tconsts[chave] = f'tt{escolhido:07d}'
                    stats['genero_casamento_imdb'] += 1
                else:
                    generos[chave] = None
                    stats['sem_casamento_imdb'] += 1

    for item in vod:
        chave = item.chave_titulo
        item.genero = generos.get(chave)
        item.imdb = tconsts.get(chave)
        if not item.logo and mapa_imagens:
            item.logo = mapa_imagens.imagem_de(item.titulo, item.ano,
                                               item.imdb)
    stats['titulos_com_genero'] = sum(1 for g in generos.values() if g)
    stats['titulos_adulto'] = sum(1 for g in generos.values() if g == 'Adulto')
    stats['itens_com_logo'] = sum(1 for i in vod if i.logo)
    # devolve também o que foi resolvido, para gravar cache
    resolvidos = {chave: {'genero': generos.get(chave),
                          'imdb': tconsts.get(chave)}
                  for chave in unicos if chave in generos}
    return stats, resolvidos


def dedupe(itens, escopo='global'):
    """Nome repetido pode; URL repetida entra uma vez (primeira fonte
    vence — a ordem das fontes na linha de comando manda).
    escopo='global': URL única na saída inteira (mescla de fontes).
    escopo='tipo': URL única dentro de cada tipo (como o
    conversor_catalogo.py, que deduplica por arquivo — a mesma URL pode
    existir como série e como anime)."""
    vistos = set()
    saida = []
    removidas = 0
    for item in itens:
        chave = item.url if escopo == 'global' else (item.tipo, item.url)
        if chave in vistos:
            removidas += 1
            continue
        vistos.add(chave)
        saida.append(item)
    return saida, removidas
