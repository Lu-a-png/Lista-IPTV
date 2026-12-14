#!/usr/bin/env python3
"""Conversor de listas IPTV/VOD (Lu-a-png) — várias fontes, vários formatos.

Entradas (--fonte, repetível; a ordem manda no dedupe por URL):
    catalogo:<pasta>           JSON do buscador do catálogo (vod/canais/radios)
    m3u:<arquivo.m3u>       lista M3U/M3U8 qualquer (ex.: Brazuka)
    xtream                  painel Xtream Codes via player_api.php
                            (XTREAM_HOST/XTREAM_USER/XTREAM_PASS no ambiente)
    xtream-fixture:<pasta>  respostas da API Xtream em JSON local (teste)

Saídas (--formato, lista separada por vírgula):
    unico     M3U mesclado (group-title "Tipo | Gênero") + mais18.m3u
    generos   M3U por tipo+gênero (estrutura on-demand) + mais18/
    json      JSON estruturado por título, com origem de cada item
    canais    só canais.m3u e radios.m3u

Enriquecimento: gênero mais específico via IMDb (sem casamento =
"Sem Gênero", nunca inventado), tvg-logo só de imagem conhecida,
adultos sempre fora das listas principais, dedupe por URL (nome
repetido pode). URLs de stream 100% intactas. Não testa streams.

Exemplos:
    python3 conversor.py --fonte catalogo:~/workspace/iptv/fontes/catalogo \
        --formato generos,canais --saida ~/workspace/iptv/conversor/saida
    python3 conversor.py --fonte m3u:~/workspace/iptv/fontes/brazuka_filmes_series_raw.m3u \
        --formato unico --saida /tmp/brazuka
    python3 conversor.py --fonte m3u:brazuka.m3u --fonte catalogo:pasta_catalogo \
        --formato unico,generos --saida /tmp/mescla
    XTREAM_HOST=http://painel:8080 XTREAM_USER=u XTREAM_PASS=p \
        python3 conversor.py --fonte xtream --formato generos --saida /tmp/xtream
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from entradas import Xtream, ler_m3u, ler_catalogo, ler_xtream_get          # noqa: E402
from nucleo import MapaImagens, dedupe, enriquecer      # noqa: E402
import saidas                                           # noqa: E402

PASTA = Path(__file__).resolve().parent
FONTES = PASTA.parent / 'fontes'


def ler_fonte(spec, args):
    if spec.startswith('catalogo:'):
        return ler_catalogo(spec[len('catalogo:'):])
    if spec.startswith('m3u:'):
        return ler_m3u(spec[len('m3u:'):])
    if spec.startswith('xtream-fixture:'):
        return Xtream(fixture=spec[len('xtream-fixture:'):],
                      host=args.xtream_host).ler(
                          episodios=not args.xtream_sem_episodios,
                          live_ext=args.xtream_live_ext)
    if spec == 'xtream-get':
        return ler_xtream_get(via_api=args.xtream_via_api,
                              episodios=not args.xtream_sem_episodios,
                              live_ext=args.xtream_live_ext)
    if spec.startswith('xtream-get-fixture:'):
        return ler_xtream_get(
            fixture_arquivo=spec[len('xtream-get-fixture:'):])
    if spec == 'xtream':
        return Xtream(host=args.xtream_host, usuario=args.xtream_user,
                      senha=args.xtream_pass).ler(
                          episodios=not args.xtream_sem_episodios,
                          live_ext=args.xtream_live_ext)
    raise SystemExit(f'ERRO: fonte desconhecida: {spec!r} '
                     '(use catalogo:, m3u:, xtream ou xtream-fixture:)')


def main():
    parser = argparse.ArgumentParser(
        description='Conversor de listas: Catálogo/M3U/Xtream -> '
                    'M3U único, por gênero, JSON, canais/rádios.')
    parser.add_argument('--fonte', action='append', required=True,
                        help='catalogo:<pasta> | m3u:<arquivo> | xtream | xtream-get | '
                             'xtream-fixture:<pasta> (repetível)')
    parser.add_argument('--formato', default='unico',
                        help='unico,generos,json,canais (padrão: unico)')
    parser.add_argument('--saida', type=Path, required=True,
                        help='pasta de saída')
    parser.add_argument('--nome', default='mesclada',
                        help='nome base do M3U único/JSON (padrão: mesclada)')
    parser.add_argument('--imdb-dir', type=Path, default=FONTES / 'imdb')
    parser.add_argument('--imagens', type=Path,
                        default=FONTES / 'imagens_titulos_com_imagem.json',
                        help='mapa de imagens conhecidas')
    parser.add_argument('--mapa-generos', type=Path, default=None,
                        help='JSON título->gênero (manual, tem prioridade)')
    parser.add_argument('--cache', type=Path,
                        default=PASTA / 'generos_cache.json',
                        help='cache de gêneros deste conversor')
    parser.add_argument('--dedupe', choices=('global', 'tipo'),
                        default='global',
                        help='global: URL única na saída (mescla); '
                             'tipo: URL única por tipo (padrão do '
                             'conversor_catalogo.py)')
    parser.add_argument('--sem-imdb', action='store_true',
                        help='não casar no IMDb (só mapa/cache/tconst)')
    parser.add_argument('--sem-cache', action='store_true')
    parser.add_argument('--xtream-host', default=None,
                        help='host do painel (ou XTREAM_HOST)')
    parser.add_argument('--xtream-user', default=None,
                        help='usuário (prefira XTREAM_USER no ambiente)')
    parser.add_argument('--xtream-pass', default=None,
                        help='senha (prefira XTREAM_PASS no ambiente)')
    parser.add_argument('--xtream-via-api', action='store_true',
                        help='com fonte xtream-get: derivar a base do '
                             'painel e usar player_api.php')
    parser.add_argument('--xtream-sem-episodios', action='store_true',
                        help='não buscar episódios das séries Xtream')
    parser.add_argument('--xtream-live-ext', default='ts',
                        help='extensão dos canais ao vivo Xtream (ts/m3u8)')
    args = parser.parse_args()

    itens = []
    for spec in args.fonte:
        lidos = ler_fonte(spec, args)
        por_tipo = Counter(i.tipo for i in lidos)
        print(f'Fonte {spec.split(":")[0]}: {len(lidos)} itens '
              f'{dict(sorted(por_tipo.items()))}')
        itens.extend(lidos)

    itens, removidas = dedupe(itens, args.dedupe)
    print(f'Dedupe por URL ({args.dedupe}): {removidas} duplicadas removidas; '
          f'{len(itens)} itens únicos')

    cache = {}
    if not args.sem_cache:
        # semeia com o cache do conversor do catálogo, se existir
        cache_catalogo = FONTES / 'catalogo' / 'generos_cache.json'
        if cache_catalogo.exists():
            cache.update(json.loads(cache_catalogo.read_text(encoding='utf-8')))
        if args.cache.exists():
            cache.update(json.loads(args.cache.read_text(encoding='utf-8')))
        if cache:
            print(f'Cache de gêneros: {len(cache)} títulos')

    mapa_manual = None
    if args.mapa_generos and args.mapa_generos.exists():
        mapa_manual = json.loads(args.mapa_generos.read_text(encoding='utf-8'))

    mapa_imagens = MapaImagens(args.imagens)
    if len(mapa_imagens):
        print(f'Mapa de imagens: {len(mapa_imagens)} chaves conhecidas')

    stats, resolvidos = enriquecer(
        itens, mapa_imagens=mapa_imagens, imdb_dir=args.imdb_dir,
        cache=cache, mapa_manual=mapa_manual,
        usar_imdb=not args.sem_imdb)
    print('Enriquecimento:', dict(sorted(stats.items())))

    if resolvidos and not args.sem_cache:
        cache.update(resolvidos)
        args.cache.write_text(
            json.dumps(cache, ensure_ascii=False, separators=(',', ':')),
            encoding='utf-8')
        print(f'Cache gravado: {args.cache} ({len(cache)} títulos)')

    adultos = sum(1 for i in itens if i.adulto)
    print(f'Itens adultos (fora das principais): {adultos}')

    args.saida.mkdir(parents=True, exist_ok=True)
    formatos = [f.strip() for f in args.formato.split(',') if f.strip()]
    for formato in formatos:
        if formato == 'unico':
            contagens = saidas.saida_unico(itens, args.saida, args.nome)
        elif formato == 'generos':
            contagens = saidas.saida_generos(itens, args.saida)
        elif formato == 'json':
            contagens = saidas.saida_json(itens, args.saida, args.nome)
        elif formato == 'canais':
            contagens = saidas.saida_canais(itens, args.saida)
        else:
            raise SystemExit(f'ERRO: formato desconhecido: {formato!r}')
        total = sum(contagens.values())
        print(f'Saída {formato}: {len(contagens)} arquivo(s), '
              f'{total} itens em {args.saida}')
        for nome, n in sorted(contagens.items()):
            print(f'  {nome}: {n}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
