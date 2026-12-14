#!/usr/bin/env python3
"""Saídas do conversor: M3U único mesclado, M3U por tipo+gênero
(estrutura on-demand, +18 em subpasta), JSON estruturado e M3U só de
canais/rádios. Adultos nunca entram nas listas principais.
"""

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from nucleo import TIPOS_VOD, normalize, slug


def _extinf(item, grupo):
    partes = ['#EXTINF:-1']
    if item.tipo in TIPOS_VOD:
        partes.append(f'tvg-type="{TIPOS_VOD[item.tipo][1]}"')
    if item.logo:
        partes.append(f'tvg-logo="{item.logo}"')
    partes.append(f'group-title="{grupo}",{item.nome}')
    return ' '.join(partes)


def _escrever_m3u(caminho, pares):
    """pares: lista de (item, grupo), já ordenada."""
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with open(caminho, 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for item, grupo in pares:
            f.write(_extinf(item, grupo) + '\n')
            for extra in item.extras:
                f.write(extra + '\n')
            f.write(item.url + '\n')
    return len(pares)


def _ordenar_vod(itens):
    return sorted(itens, key=lambda i: (i.grupo_vod(),) + i.ordem())


def saida_unico(itens, pasta, nome='mesclada'):
    """Um M3U VOD mesclado (group-title 'Tipo | Gênero') + mais18.m3u.
    Canais/rádios, se houver, vão em arquivos próprios ao lado."""
    pasta = Path(pasta)
    contagens = {}
    vod = [i for i in itens if i.tipo in TIPOS_VOD and not i.adulto]
    adultos = [i for i in itens if i.tipo in TIPOS_VOD and i.adulto]
    contagens[f'{nome}.m3u'] = _escrever_m3u(
        pasta / f'{nome}.m3u',
        [(i, i.grupo_vod()) for i in _ordenar_vod(vod)])
    if adultos:
        contagens['mais18.m3u'] = _escrever_m3u(
            pasta / 'mais18.m3u',
            [(i, i.grupo_vod()) for i in _ordenar_vod(adultos)])
    contagens.update(saida_canais(itens, pasta))
    return contagens


def saida_generos(itens, pasta):
    """Estrutura on-demand: Filmes_<Gênero>.m3u, Series_..., Animes_...,
    Doramas_... e mais18/<Tipo>_Adulto.m3u."""
    pasta = Path(pasta)
    arquivos = defaultdict(list)
    for item in itens:
        if item.tipo not in TIPOS_VOD:
            continue
        prefixo_arquivo = TIPOS_VOD[item.tipo][2]
        genero = item.genero or 'Sem Gênero'
        if item.adulto:
            caminho = pasta / 'mais18' / f'{prefixo_arquivo}_Adulto.m3u'
        else:
            caminho = pasta / f'{prefixo_arquivo}_{slug(genero)}.m3u'
        arquivos[caminho].append(item)
    contagens = {}
    for caminho in sorted(arquivos):
        ordenados = sorted(arquivos[caminho], key=lambda i: i.ordem())
        rel = str(caminho.relative_to(pasta))
        contagens[rel] = _escrever_m3u(
            caminho, [(i, i.grupo_vod()) for i in ordenados])
    return contagens


def saida_canais(itens, pasta):
    """Só canais ao vivo (canais.m3u) e só rádios (radios.m3u)."""
    pasta = Path(pasta)
    contagens = {}
    canais = [i for i in itens if i.tipo == 'canal']
    if canais:
        ordenados = sorted(
            canais, key=lambda i: (i.grupo or 'Sem Categoria',
                                   normalize(i.titulo), i.url))
        contagens['canais.m3u'] = _escrever_m3u(
            pasta / 'canais.m3u',
            [(i, i.grupo or 'Sem Categoria') for i in ordenados])
    radios = [i for i in itens if i.tipo == 'radio']
    if radios:
        ordenados = sorted(radios, key=lambda i: (normalize(i.titulo),
                                                  i.url))
        contagens['radios.m3u'] = _escrever_m3u(
            pasta / 'radios.m3u',
            [(i, i.grupo or 'Rádios') for i in ordenados])
    return contagens


def saida_json(itens, pasta, nome='catalogo'):
    """JSON estruturado por título, com origem de cada item.
    Atenção: catálogos grandes geram JSON grande."""
    pasta = Path(pasta)
    pasta.mkdir(parents=True, exist_ok=True)
    titulos = {}
    canais, radios = [], []
    for item in itens:
        if item.tipo in TIPOS_VOD:
            chave = item.chave_titulo
            entrada = titulos.get(chave)
            if entrada is None:
                entrada = {
                    'titulo': item.titulo, 'ano': item.ano,
                    'tipo': item.tipo,
                    'genero': item.genero or 'Sem Gênero',
                    'adulto': item.adulto,
                    'imagem': item.logo, 'imdb': item.imdb, 'itens': [],
                }
                titulos[chave] = entrada
            if not entrada['imagem'] and item.logo:
                entrada['imagem'] = item.logo
            entrada['itens'].append({
                'nome': item.nome, 'temporada': item.temporada,
                'episodio': item.episodio, 'versao': item.versao,
                'url': item.url, 'origem': item.origem,
            })
        elif item.tipo == 'canal':
            canais.append({'nome': item.nome, 'grupo': item.grupo,
                           'logo': item.logo, 'url': item.url,
                           'origem': item.origem,
                           'extras': list(item.extras)})
        elif item.tipo == 'radio':
            radios.append({'nome': item.nome, 'grupo': item.grupo,
                           'logo': item.logo, 'url': item.url,
                           'origem': item.origem})
    lista_titulos = sorted(
        titulos.values(),
        key=lambda t: (t['tipo'], normalize(t['titulo']), t['ano'] or 0))
    for t in lista_titulos:
        t['itens'].sort(key=lambda i: (i['temporada'] or 0,
                                       i['episodio'] or 0, i['nome'],
                                       i['url']))
    dados = {
        'metadados': {
            'gerado_em': datetime.now(timezone.utc).isoformat(),
            'titulos_vod': len(lista_titulos),
            'itens_vod': sum(len(t['itens']) for t in lista_titulos),
            'itens_adulto': sum(len(t['itens']) for t in lista_titulos
                                if t['adulto']),
            'canais': len(canais), 'radios': len(radios),
            'origens': dict(Counter(i.origem for i in itens)),
        },
        'titulos': lista_titulos, 'canais': canais, 'radios': radios,
    }
    caminho = pasta / f'{nome}.json'
    with open(caminho, 'w', encoding='utf-8') as f:
        json.dump(dados, f, ensure_ascii=False, separators=(',', ':'))
    return {f'{nome}.json': dados['metadados']['itens_vod']
            + len(canais) + len(radios)}
