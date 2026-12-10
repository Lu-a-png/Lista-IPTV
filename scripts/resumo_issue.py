#!/usr/bin/env python3
"""Lê o relatório JSON mais recente da checagem (relatorios/relatorio_*.json)
e abre uma issue no repo com o resumo: contagens por lista, nomes dos canais
mortos e nomes das trocas seguras encontradas.

Só contagens e NOMES de canais — nunca URLs de stream na issue.
Usado pelo workflow .github/workflows/checagem-semanal.yml.
Nada é aplicado às listas — só relata.
"""
import glob
import json
import os
import subprocess
import sys

relatorios = sorted(glob.glob('relatorios/relatorio_*.json'))
if not relatorios:
    print('nenhum relatório encontrado')
    sys.exit(1)

rel = json.load(open(relatorios[-1], encoding='utf-8'))
linhas = [f"# Checagem semanal — {rel.get('data', '')}", '']
for nome, info in rel.get('listas', {}).items():
    c = info['contagem']
    linhas.append(
        f"- **{nome}** ({info['total']} entradas): vivo {c.get('vivo', 0)} | "
        f"morto {c.get('morto', 0)} | bloqueado {c.get('bloqueado', 0)} | "
        f"sem resposta {c.get('sem_resposta', 0)} | pulado {c.get('pulado', 0)}"
    )
    mortos = [d['nome'] for d in info.get('detalhes', {}).get('morto', [])]
    if mortos:
        linhas.append(f"  - Mortos: {', '.join(mortos[:50])}"
                       + (' ...' if len(mortos) > 50 else ''))
linhas.append('')
trocas = rel.get('trocas_seguras', [])
linhas.append(f"Trocas seguras encontradas: **{len(trocas)}**")
for t in trocas[:20]:
    linhas.append(f"- {t.get('nome', '')} ({t.get('fonte', '')})")
if len(trocas) > 20:
    linhas.append(f"- ... e mais {len(trocas) - 20}")
linhas.append('')
linhas.append('Relatório completo no commit desta execução, em `relatorios/`.')
linhas.append('Nada foi alterado nas listas — qualquer mudança precisa de aprovação.')

titulo = f"Checagem semanal {rel.get('data', '')}"
corpo = '\n'.join(linhas)
open('/tmp/resumo_issue.md', 'w', encoding='utf-8').write(corpo)
token = os.environ.get('GH_TOKEN')
if not token:
    print('GH_TOKEN não definido — issue não criada (o workflow define GH_TOKEN)')
    sys.exit(1)
subprocess.run(
    ['gh', 'issue', 'create', '--title', titulo, '--body-file', '/tmp/resumo_issue.md'],
    check=True, env={**os.environ, 'GH_TOKEN': token},
)
print('issue criada:', titulo)
