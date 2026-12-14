"""Importação do histórico: giras antigas (uma aba por data) e retornos.

Roda depois da importação dos cadastros (``flask importar``), porque precisa
dos médiuns e da ficha espiritual para saber qual entidade atendeu.

Abas de gira
------------
O nome da aba é a data: ``11122026``, ``290526`` ou ``1506`` (sem ano = 2025).
Cópias ("Cópia de ...") e modelos são ignorados. Cada aba tem blocos
(Corrente, Auxiliares, Colaborador, Consulentes), cada um com um cabeçalho
(Parentesco, Retorno, 7 Flechas e uma coluna por linha). Em cada linha da
gira a célula traz a entidade que atendeu, o médium (``Jessica``) ou ``GERAL``
(a pessoa se inscreveu na linha).

Abas de retorno
---------------
``RETORNO``, ``RETORNO2025`` e ``Página17``: Data (gira em que a entidade
pediu), Previsão e, nas colunas das linhas, a entidade ou o médium.
Situação: concluído se a pessoa voltou e passou com aquela entidade depois;
pendente se foi pedido nos últimos 120 dias; mais antigo vira cancelado
(histórico), com observação.

Idempotente: uma gira já existente na mesma data é pulada e um retorno igual
(pessoa, entidade e data prevista) não é criado de novo.
"""

import difflib
import re
from datetime import date, datetime, time, timedelta

from .extensions import db
from .gira import tipo_sugerido
from .importacao import (
    _CATEGORIAS,
    _LINHAS,
    ORIGEM,
    Relatorio,
    _criar_pessoa,
    _referencia_medium,
    corrigir,
    encontrar_pessoa,
    ler_planilha,
    texto,
    util,
)
from .models import (
    CATEGORIAS_TODAS_LINHAS,
    Conversa,
    Entidade,
    Gira,
    Inscricao,
    InscricaoLinha,
    Linha,
    PedidoSeteFlechas,
    Pessoa,
    Presenca,
    Retorno,
    garantir_linhas_padrao,
)
from .utils import chave

ORIGEM_GIRA = "Importado da planilha (histórico)"
DIAS_RETORNO_PENDENTE = 120

_LINHAS_EXTRA = {
    "p.agua": "Povo d'Água", "pagua": "Povo d'Água", "povodeagua": "Povo d'Água",
    "malandro": "Malandragem", "malandros": "Malandragem",
    "pretovelhos": "Preto Velho", "pretavelha": "Preto Velho",
}
_CATEGORIAS_BLOCO = dict(_CATEGORIAS, consulentes="Consulente", correntes="Corrente")
_IGNORAR_NOMES = {"para acrescentar", "nome", "cpf", "total", "geral"}

PEDIDOS = [("orient", "Orientação espiritual"), ("pano", "Consagrar pano"),
           ("guia", "Consagrar guiada")]


# ---------------------------------------------------------------------------
# Datas
# ---------------------------------------------------------------------------


def data_da_aba(nome):
    """'11122026' / '290526' / '1506' -> date; outra coisa -> None."""
    n = nome.strip()
    if not n.isdigit():
        return None
    try:
        if len(n) == 8:
            return date(int(n[4:]), int(n[2:4]), int(n[:2]))
        if len(n) == 6:
            return date(2000 + int(n[4:]), int(n[2:4]), int(n[:2]))
        if len(n) == 4:
            return date(2025, int(n[2:]), int(n[:2]))
    except ValueError:
        return None
    return None


def ler_data(valor):
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    t = texto(valor)
    if not t:
        return None
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", t)
    if m:
        d, mes, a = (int(x) for x in m.groups())
        a = a + 2000 if a < 100 else a
        try:
            return date(a, mes, d)
        except ValueError:
            return None
    digitos = re.sub(r"\D", "", re.sub(r"\.0$", "", t))
    return data_da_aba(digitos) if len(digitos) in (6, 8) else None


# ---------------------------------------------------------------------------
# Quem atendeu
# ---------------------------------------------------------------------------


def _compacto(t):
    return re.sub(r"[^a-z0-9]", "", chave(t or ""))


def _linha_do_cabecalho(celula):
    c = re.sub(r"[\s']", "", chave(texto(celula) or ""))
    return _LINHAS.get(c) or _LINHAS_EXTRA.get(c)


class Resolvedor:
    """Acha a entidade citada numa célula (nome da entidade ou do médium)."""

    def __init__(self, rel):
        self.rel = rel
        # nome completo: evita que um nome solto cadastrado pelas giras ("Jessica")
        # deixe a referência ao médium ambígua
        self.mediuns = [p for p in Pessoa.query.filter(Pessoa.categoria != "Consulente")
                        if len(p.nome_chave.split()) >= 2]
        self.entidades = Entidade.query.all()
        self.cache = {}

    def _por_nome(self, alvo, candidatas):
        k, comp = chave(alvo), _compacto(alvo)
        if not comp:
            return None
        iguais = [e for e in candidatas if e.nome and (e.nome_chave == k or _compacto(e.nome) == comp)]
        if not iguais and len(comp) >= 4:
            # uma palavra que só aparece numa entidade ('Quiteria' -> 'Maria Quitéria')
            iguais = [e for e in candidatas if e.nome and comp in _compacto(e.nome)]
        if not iguais and len(comp) >= 5:
            iguais = [e for e in candidatas if e.nome
                      and difflib.SequenceMatcher(None, comp, _compacto(e.nome)).ratio() >= 0.85]
        nomes = {chave(e.nome) for e in iguais}
        return iguais if len(nomes) == 1 else None

    def entidade(self, valor, linha=None):
        """Devolve a Entidade, ou None. ``linha`` restringe à coluna da gira."""
        bruto = util(valor)
        if not bruto:
            return None
        chave_cache = (chave(bruto), linha.id if linha else None)
        if chave_cache in self.cache:
            return self.cache[chave_cache]
        alvo = corrigir(bruto) or bruto
        candidatas = [e for e in self.entidades if linha is None or e.linha_id == linha.id]
        achadas = self._por_nome(alvo, candidatas)
        escolhida = None
        if achadas:
            # mesma entidade em mais de um médium: a da linha certa já filtrou; pega a primeira
            escolhida = achadas[0]
        else:
            medium, _, _ = _referencia_medium(alvo, self.mediuns)
            if medium is not None and linha is not None:
                da_linha = [e for e in self.entidades
                            if e.medium_id == medium.id and e.linha_id == linha.id]
                if len(da_linha) == 1:
                    escolhida = da_linha[0]
                elif not da_linha:
                    # o médium trabalhou nessa linha com uma entidade que ainda não deu nome
                    escolhida = Entidade(medium=medium, linha=linha, nome=None)
                    medium.incorpora = True
                    db.session.add(escolhida)
                    db.session.flush()
                    self.entidades.append(escolhida)
                    self.rel.conta("entidades sem nome criadas (médium citado na linha)")
        self.cache[chave_cache] = escolhida
        return escolhida

    def entidade_em_texto(self, valor):
        """Retorno escrito livre ('7 Flechas falar', 'Pombo Quiteria')."""
        bruto = util(valor)
        if not bruto:
            return None
        direta = self.entidade(bruto)
        if direta:
            return direta
        comp = _compacto(bruto)
        achadas = [e for e in self.entidades if e.nome and len(_compacto(e.nome)) >= 4
                   and _compacto(e.nome) in comp]
        nomes = {chave(e.nome) for e in achadas}
        return achadas[0] if len(nomes) == 1 else None


# ---------------------------------------------------------------------------
# Pessoas
# ---------------------------------------------------------------------------


class Pessoas:
    def __init__(self, rel):
        self.rel = rel
        self.todas = Pessoa.query.all()

    def achar(self, nome, categoria):
        p = encontrar_pessoa(nome)
        if p:
            return p
        k = chave(nome)
        if len(k.split()) == 1:
            # só o primeiro nome: aceita se houver uma única pessoa da mesma categoria
            mesmos = [x for x in self.todas if x.categoria == categoria
                      and x.nome_chave.split()[:1] == [k]]
            if len(mesmos) == 1:
                return mesmos[0]
        parecidas = [x for x in self.todas
                     if x.nome_chave[:1] == k[:1]
                     and difflib.SequenceMatcher(None, k, x.nome_chave).ratio() >= 0.92]
        if len(parecidas) == 1:
            self.rel.pendencia("Nomes ligados por grafia parecida (confira)",
                               f"'{nome.strip()}' -> {parecidas[0].nome}")
            return parecidas[0]
        p = _criar_pessoa(nome, categoria, self.rel)
        self.todas.append(p)
        self.rel.pendencia("Pessoas que só aparecem nas giras (cadastradas agora; confira se não são repetidas)",
                           p.nome)
        return p


# ---------------------------------------------------------------------------
# Giras
# ---------------------------------------------------------------------------


def _cabecalho(linha):
    """Se a linha é cabeçalho de bloco, devolve (categoria, col_nome, colunas)."""
    for i, cel in enumerate(linha):
        cat = _CATEGORIAS_BLOCO.get(re.sub(r"\s", "", chave(texto(cel) or "")))
        if cat:
            cols = {"linhas": {}}
            for j, c in enumerate(linha):
                nome_linha = _linha_do_cabecalho(c)
                k = _compacto(texto(c))
                if nome_linha:
                    cols["linhas"][j] = nome_linha
                elif k == "retorno":
                    cols["retorno"] = j
                elif k in ("7flechas", "seteflechas"):
                    cols["sete"] = j
            return cat, i, cols
    return None


def _importar_aba_gira(dia, linhas, rel, res, pessoas, linhas_db):
    if Gira.query.filter_by(data=dia).first():
        rel.conta("giras já existentes (puladas)")
        return
    gira = Gira(data=dia, tipo=tipo_sugerido(dia), descricao="Importada da planilha",
                encerrada=dia < date.today(), atualizado_por=ORIGEM_GIRA)
    db.session.add(gira)
    db.session.flush()
    categoria, col_nome, cols = None, None, {"linhas": {}}
    inscricoes, presentes = {}, set()
    hora = datetime.combine(dia, time(19, 0))
    for linha in linhas:
        cab = _cabecalho(linha)
        if cab:
            categoria, col_nome, novas = cab
            if novas["linhas"]:
                cols = novas
            continue
        if categoria is None or col_nome is None or col_nome >= len(linha):
            continue
        nome = util(linha[col_nome])
        if not nome or chave(nome) in _IGNORAR_NOMES or re.fullmatch(r"[\d\s.,/-]+", nome) \
                or len(chave(nome)) < 3:
            continue
        pessoa = pessoas.achar(nome, categoria)
        insc = inscricoes.get(pessoa.id)
        if insc is None:
            hora += timedelta(minutes=2)
            insc = Inscricao(gira=gira, pessoa=pessoa, categoria=categoria, chegada=hora,
                             todas_linhas=categoria in CATEGORIAS_TODAS_LINHAS,
                             registrado_por=ORIGEM_GIRA)
            db.session.add(insc)
            inscricoes[pessoa.id] = insc
            rel.conta("inscrições nas giras")
        if categoria in ("Corrente", "Auxiliar"):
            presentes.add(pessoa.id)
        notas = []
        for j, nome_linha in cols["linhas"].items():
            valor = util(linha[j]) if j < len(linha) else None
            if not valor or valor in ("True", "False"):
                continue
            linha_db = linhas_db[nome_linha]
            if not insc.todas_linhas and linha_db.id not in {l.linha_id for l in insc.linhas}:
                insc.linhas.append(InscricaoLinha(linha_id=linha_db.id))
            if chave(valor) == "geral":
                continue
            ent = res.entidade(valor, linha_db)
            if ent is None:
                notas.append(f"{nome_linha}: {valor}")
                rel.pendencia("Atendimentos sem entidade identificada (ficaram na observação da inscrição)",
                              f"{dia:%d/%m/%Y} {pessoa.nome} - {nome_linha}: '{valor}'")
                continue
            hora_conv = hora + timedelta(minutes=30)
            db.session.add(Conversa(gira=gira, inscricao=insc, linha_id=linha_db.id, entidade=ent,
                                    situacao="atendido", chamado_em=hora_conv,
                                    encerrado_em=hora_conv + timedelta(minutes=10),
                                    registrado_por=ORIGEM_GIRA))
            presentes.add(ent.medium_id)
            rel.conta("atendimentos")
        if "sete" in cols and cols["sete"] < len(linha):
            pedido = util(linha[cols["sete"]])
            if pedido:
                tipo = next((t for k, t in PEDIDOS if k in chave(pedido)), None)
                if tipo and tipo not in {p.tipo for p in insc.pedidos}:
                    insc.pedidos.append(PedidoSeteFlechas(tipo=tipo, situacao="atendido",
                                                          registrado_por=ORIGEM_GIRA))
                    rel.conta("pedidos ao Sete Flechas")
                elif not tipo:
                    notas.append(f"7 Flechas: {pedido}")
        if "retorno" in cols and cols["retorno"] < len(linha):
            ret = util(linha[cols["retorno"]])
            if ret:
                notas.append(f"Retorno: {ret}")
        if notas:
            obs = "; ".join(filter(None, [insc.observacao] + notas))
            insc.observacao = obs[:200]
    for pessoa_id in presentes:
        db.session.add(Presenca(gira=gira, pessoa_id=pessoa_id, presente=True,
                                registrado_por=ORIGEM_GIRA))
    if not inscricoes:
        db.session.delete(gira)
        rel.conta("abas de gira vazias (puladas)")
        return
    rel.conta("giras importadas")
    db.session.flush()


# ---------------------------------------------------------------------------
# Retornos
# ---------------------------------------------------------------------------


def _cabecalho_retorno(linha):
    ks = [_compacto(texto(c)) for c in linha]
    if "data" not in ks or "previsao" not in ks:
        return None
    col_nome = next((i for i, k in enumerate(ks) if k in ("consulente", "nome", "mediuns")), 0)
    linhas = {j: _linha_do_cabecalho(c) for j, c in enumerate(linha) if _linha_do_cabecalho(c)}
    return {"nome": col_nome, "data": ks.index("data"), "prev": ks.index("previsao"), "linhas": linhas}


def _importar_aba_retorno(nome_aba, linhas, rel, res, pessoas, linhas_db, hoje):
    cols = None
    for linha in linhas:
        cab = _cabecalho_retorno(linha)
        if cab:
            cols = cab
            continue
        if cols is None:
            continue
        cel = lambda i: linha[i] if i < len(linha) else None  # noqa: E731
        nome = util(cel(cols["nome"]))
        if not nome or len(chave(nome)) < 3:
            continue
        pedido_em = ler_data(cel(cols["data"]))
        if pedido_em is None:
            rel.conta("retornos sem data (não importados)")
            rel.pendencia("Retornos sem data na planilha (não importados)", f"{nome_aba}: {nome.strip()}")
            continue
        prevista = ler_data(cel(cols["prev"]))
        if prevista is None or prevista < pedido_em:
            prevista = pedido_em + timedelta(days=7)
        pessoa = pessoas.achar(nome, "Consulente")
        alvos = []
        for j, nome_linha in cols["linhas"].items():
            valor = util(cel(j))
            if not valor:
                continue
            for parte in re.split(r"[,/;]", valor):
                if not util(parte):
                    continue
                ent = res.entidade(parte, linhas_db[nome_linha])
                if ent is None:
                    rel.pendencia("Retornos com entidade não identificada (ficaram na observação)",
                                  f"{pessoa.nome} - {nome_linha}: '{parte.strip()}'")
                alvos.append((ent, f"{nome_linha}: {parte.strip()}"))
        if not alvos:
            alvos = [(None, None)]
        for ent, descricao in alvos:
            ja = Retorno.query.filter_by(pessoa_id=pessoa.id, data_prevista=prevista,
                                         entidade_id=ent.id if ent else None).first()
            if ja:
                rel.conta("retornos já existentes (pulados)")
                continue
            obs = ORIGEM if ent else f"{ORIGEM}" + (f" ({descricao})" if descricao else "")
            r = Retorno(pessoa=pessoa, entidade=ent, data_prevista=prevista, observacao=obs[:300],
                        registrado_por=ORIGEM_GIRA,
                        registrado_em=datetime.combine(pedido_em, time(21, 0)))
            origem = _conversa_na_data(pessoa, ent, pedido_em)
            if origem:
                r.conversa_origem = origem
            volta = _voltou_depois(pessoa, ent, pedido_em)
            if volta:
                r.situacao, r.concluido_em = "concluido", volta
                volta_conv = _conversa_que_cumpre(pessoa, ent, pedido_em)
                if volta_conv and volta_conv.retorno_id is None:
                    db.session.add(r)
                    db.session.flush()
                    volta_conv.retorno = r
                rel.conta("retornos concluídos")
            elif (hoje - pedido_em).days <= DIAS_RETORNO_PENDENTE:
                rel.conta("retornos pendentes")
            else:
                r.situacao = "cancelado"
                r.observacao = (f"{obs} - histórico: mais de {DIAS_RETORNO_PENDENTE} dias "
                                "sem volta registrada")[:300]
                rel.conta("retornos antigos sem volta (histórico)")
            db.session.add(r)
    db.session.flush()


def _conversas_da_pessoa(pessoa, ent):
    q = Conversa.query.join(Inscricao).join(Gira, Conversa.gira_id == Gira.id) \
        .filter(Inscricao.pessoa_id == pessoa.id, Conversa.situacao == "atendido")
    if ent is not None:
        q = q.filter(Conversa.entidade_id == ent.id)
    return q


def _conversa_na_data(pessoa, ent, dia):
    if ent is None:
        return None
    return _conversas_da_pessoa(pessoa, ent).filter(Gira.data == dia).first()


def _conversa_que_cumpre(pessoa, ent, dia):
    if ent is None:
        return None
    return _conversas_da_pessoa(pessoa, ent).filter(Gira.data > dia).order_by(Gira.data).first()


def _voltou_depois(pessoa, ent, dia):
    """Data/hora em que a pessoa voltou e passou com a entidade (ou, sem entidade,
    em que voltou a uma gira)."""
    if ent is not None:
        c = _conversa_que_cumpre(pessoa, ent, dia)
        if c:
            return c.chamado_em
        # coluna "Retorno" da gira citando a entidade
        for insc in Inscricao.query.join(Gira).filter(Inscricao.pessoa_id == pessoa.id,
                                                      Gira.data > dia).order_by(Gira.data):
            if insc.observacao and ent.nome and _compacto(ent.nome) in _compacto(insc.observacao):
                return datetime.combine(insc.gira.data, time(20, 0))
        return None
    insc = Inscricao.query.join(Gira).filter(Inscricao.pessoa_id == pessoa.id, Gira.data > dia) \
        .order_by(Gira.data).first()
    return datetime.combine(insc.gira.data, time(20, 0)) if insc else None


# ---------------------------------------------------------------------------
# Orquestração
# ---------------------------------------------------------------------------

ABAS_RETORNO = ("retorno", "retorno2025", "pagina17")


def desfazer_historico():
    """Apaga o que uma importação anterior do histórico criou (giras marcadas como
    importadas e retornos importados), para importar de novo depois de completar
    apelidos ou a ficha espiritual."""
    ids = [r.id for r in Retorno.query.filter_by(registrado_por=ORIGEM_GIRA)]
    if ids:
        Conversa.query.filter(Conversa.retorno_id.in_(ids)).update(
            {Conversa.retorno_id: None}, synchronize_session=False)
        Retorno.query.filter(Retorno.id.in_(ids)).update(
            {Retorno.conversa_origem_id: None}, synchronize_session=False)
        Retorno.query.filter(Retorno.id.in_(ids)).delete(synchronize_session=False)
    n_ret = len(ids)
    giras = Gira.query.filter_by(descricao="Importada da planilha").all()
    for g in giras:
        db.session.delete(g)
    db.session.flush()
    return len(giras), n_ret


def importar_historico(caminho, hoje=None, refazer=False):
    """Importa giras antigas e retornos. Tudo numa transação."""
    hoje = hoje or date.today()
    garantir_linhas_padrao()
    if refazer:
        n_giras, n_ret = desfazer_historico()
    abas = ler_planilha(caminho)
    rel = Relatorio()
    if refazer:
        rel.conta("giras importadas antes (apagadas para refazer)", n_giras)
        rel.conta("retornos importados antes (apagados para refazer)", n_ret)
    linhas_db = {l.nome: l for l in Linha.query.all()}
    try:
        res, pessoas = Resolvedor(rel), Pessoas(rel)
        giras = sorted((data_da_aba(nome), nome) for nome in abas if data_da_aba(nome))
        vistas = set()
        for dia, nome in giras:
            if dia in vistas:
                rel.aviso(f"Aba '{nome}': já há outra aba com a data {dia:%d/%m/%Y}; pulada.")
                continue
            vistas.add(dia)
            if dia > hoje:
                rel.aviso(f"Aba '{nome}': data no futuro ({dia:%d/%m/%Y}); pulada.")
                continue
            _importar_aba_gira(dia, abas[nome], rel, res, pessoas, linhas_db)
        for nome in abas:
            if re.sub(r"\s", "", nome) in ABAS_RETORNO:
                _importar_aba_retorno(nome, abas[nome], rel, res, pessoas, linhas_db, hoje)
                rel.conta("abas de retorno usadas")
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return rel
