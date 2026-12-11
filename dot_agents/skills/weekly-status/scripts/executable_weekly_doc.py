#!/usr/bin/env python3
"""Preenche a seção semanal de um Google Doc a partir de notas Daily/ do Obsidian.

Uso:
  weekly_doc.py plan  [--end-date AAAA-MM-DD]      # mostra o rascunho, não escreve
  weekly_doc.py apply --bullets ARQUIVO [--end-date AAAA-MM-DD] [--dry-run]

Autenticação: Application Default Credentials num CLOUDSDK_CONFIG separado
(~/.config/gcloud-docs) com escopos de Docs, e quota project hcm-hyperfleet.
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

DOC_ID = "1OhiEJ9DwaEGVO8cs2VHXxWCUxKq9e6MVbW_3ZQ-dm2Y"
DOC_URL = f"https://docs.google.com/document/d/{DOC_ID}/edit"
VAULT = os.path.expanduser("~/Documents/Obsidian Vault")
CLOUDSDK_CONFIG = os.path.expanduser("~/.config/gcloud-docs")
QUOTA_PROJECT = "hcm-hyperfleet"
API = "https://docs.googleapis.com/v1/documents"
JIRA = "https://redhat.atlassian.net/browse/"
# Só chaves destes projetos viram link: sem a lista, tokens como ADR-0033 ou
# SSL-2 viravam hyperlink de Jira inexistente.
JIRA_PROJECTS = ("HYPERFLEET",)
JIRA_KEY = re.compile(r"\b(" + "|".join(JIRA_PROJECTS) + r")-\d+\b")
PR_REF = re.compile(r"\b([a-z][a-z0-9-]+)#(\d+)\b")
URL = re.compile(r"https?://[^\s)]+")

LOGIN_HINT = (
    "rode:\n"
    f"  export CLOUDSDK_CONFIG={CLOUDSDK_CONFIG}\n"
    "  gcloud auth application-default login "
    "--scopes=https://www.googleapis.com/auth/cloud-platform,"
    "https://www.googleapis.com/auth/documents,"
    "https://www.googleapis.com/auth/documents.readonly\n"
    f"  gcloud auth application-default set-quota-project {QUOTA_PROJECT}"
)


# ---------------------------------------------------------------- autenticação

def access_token():
    env = dict(os.environ, CLOUDSDK_CONFIG=CLOUDSDK_CONFIG)
    try:
        out = subprocess.run(
            ["gcloud", "auth", "application-default", "print-access-token"],
            env=env, capture_output=True, text=True, check=True,
        )
    except FileNotFoundError:
        sys.exit("ERRO: gcloud não encontrado no PATH.")
    except subprocess.CalledProcessError:
        sys.exit("ERRO: sem credenciais de Docs válidas.\n\nPara renovar,\n" + LOGIN_HINT)
    token = out.stdout.strip()
    if not token:
        sys.exit("ERRO: token vazio.\n\nPara renovar,\n" + LOGIN_HINT)
    return token


def api(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{API}/{path}" if not path.startswith("http") else path,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + access_token(),
            "x-goog-user-project": QUOTA_PROJECT,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req) as resp:
            payload = resp.read()
            return json.loads(payload) if payload else {}
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")
        sys.exit(f"ERRO: Docs API {err.code} em {method} {path}\n{detail}")


# ------------------------------------------------------------------- o vault

def last_tuesday(today=None):
    today = today or dt.date.today()
    # weekday(): segunda=0 ... terça=1
    delta = (today.weekday() - 1) % 7
    return today - dt.timedelta(days=delta)


def week_window(end_date):
    """Semana de quarta a terça que fecha em end_date."""
    return end_date - dt.timedelta(days=6), end_date


def daily_notes(start, end):
    files = []
    day = start
    while day <= end:
        path = os.path.join(VAULT, "Daily", f"{day.isoformat()}.md")
        if os.path.isfile(path):
            files.append((day, path))
        day += dt.timedelta(days=1)
    return files


PREFIX_KINDS = (
    ("blocked", ("blocked", "blocker", "bloqueado", "bloqueio")),
    ("next", ("next", "próxim", "proxim")),
    ("pto", ("pto", "férias", "ferias", "out of office", "ooo")),
)


def split_kind(text):
    """Separa o prefixo de categoria de um bullet do vault.

    Sem prefixo reconhecido, o bullet é trabalho feito. Os prefixos são
    opcionais: o hábito de escrever só "- fiz X" continua valendo.
    """
    lowered = text.lower()
    for kind, prefixes in PREFIX_KINDS:
        for prefix in prefixes:
            if lowered.startswith(prefix):
                rest = text[len(prefix):].lstrip(" :—\u2014-").strip()
                return kind, rest or text
    return "worked", text


def handoff_next_steps(start, end):
    """Bullets da seção de próximo passo dos handoffs datados na janela."""
    steps = []
    hdir = os.path.join(VAULT, "Handoffs")
    if not os.path.isdir(hdir):
        return steps
    for name in sorted(os.listdir(hdir)):
        if not name.endswith(".md"):
            continue
        with open(os.path.join(hdir, name), encoding="utf-8") as fh:
            text = fh.read()
        match = re.search(r"^date:\s*(\d{4}-\d{2}-\d{2})", text, re.M)
        if match:
            try:
                note_date = dt.date.fromisoformat(match.group(1))
            except ValueError:
                note_date = None
            if note_date and not start <= note_date <= end:
                continue
        in_next = False
        for line in text.splitlines():
            if re.match(r"^#{1,6}\s", line):
                in_next = bool(re.search(r"next|próxim|proxim", line, re.I))
                continue
            if in_next and line.lstrip()[:2] in ("- ", "* "):
                steps.append(line.lstrip()[2:].strip())
    return steps


def bullets_from_vault(start, end):
    """Bullets da janela, com a categoria que o prefixo indica."""
    entries, seen = [], set()

    def push(kind, text):
        if text and text not in seen:
            seen.add(text)
            # PTO é preenchido à mão no documento: a skill só o separa para não
            # confundir com trabalho feito.
            entries.append({"kind": kind, "text": text, "manual": kind == "pto"})

    for day, path in daily_notes(start, end):
        with open(path, encoding="utf-8") as fh:
            in_frontmatter = False
            for raw in fh:
                line = raw.rstrip("\n")
                if line.strip() == "---":
                    in_frontmatter = not in_frontmatter
                    continue
                if in_frontmatter:
                    continue
                stripped = re.sub(r"^\s*[-*]\s+(\[[ xX]\]\s+)?", "", line).strip()
                if not stripped or stripped.startswith("<!--"):
                    continue
                if line.lstrip()[:1] not in "-*":
                    continue  # só itens de lista viram bullet
                # Notas diárias às vezes listam o link da PR num bullet solto. Ele
                # repete o que o texto já diz (o script linka chaves de Jira e
                # referências `repo#n`), então não vira bullet do relatório.
                if URL.fullmatch(stripped) or all(
                    URL.fullmatch(part) for part in stripped.split()
                ):
                    continue
                kind, text = split_kind(stripped)
                push(kind, text)

    for step in handoff_next_steps(start, end):
        kind, text = split_kind(step)
        push("next" if kind == "worked" else kind, text)

    return entries


# ---------------------------------------------------------------- o documento

def paragraph_text(paragraph):
    return "".join(
        el.get("textRun", {}).get("content", "")
        for el in paragraph.get("elements", [])
    )


def paragraphs(doc):
    out = []
    for content in doc["body"]["content"]:
        if "paragraph" not in content:
            continue
        text = paragraph_text(content["paragraph"]).rstrip("\n")
        style = content["paragraph"].get("paragraphStyle", {}).get("namedStyleType", "")
        out.append({
            "start": content["startIndex"],
            "end": content["endIndex"],
            "text": text,
            "style": style,
            "bullet": "bullet" in content["paragraph"],
        })
    return out


def week_label(end_date):
    """Rótulo do bloco no formato do documento: 'Week ending on Tuesday Dec 8, 2026'."""
    return f"Week ending on {end_date.strftime('%A %b')} {end_date.day}, {end_date.year}"


def named_style(doc, kind, drop_color=False):
    """textStyle do estilo nomeado do documento, para não depender só da herança."""
    for style in doc.get("namedStyles", {}).get("styles", []):
        if style.get("namedStyleType") != kind:
            continue
        ts = style.get("textStyle", {})
        out = {
            k: ts[k] for k in ("bold", "italic", "fontSize", "weightedFontFamily", "foregroundColor")
            if k in ts
        }
        if drop_color:
            # A cor do texto normal não entra: o link aplica a dele depois.
            out.pop("foregroundColor", None)
        return out, ",".join(out)
    return {}, ""


WEEK_HEADING = re.compile(r"^week (ending on|of)\b", re.I)
DATE_CANDIDATES = (
    (re.compile(r"\b(\d{4}-\d{2}-\d{2})\b"), ("%Y-%m-%d",)),
    (re.compile(r"\b([A-Z][a-z]+\.? \d{1,2},? \d{4})\b"), ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y")),
    (re.compile(r"\b(\d{1,2} [A-Z][a-z]+ \d{4})\b"), ("%d %b %Y", "%d %B %Y")),
    (re.compile(r"\b(\d{1,2}/\d{1,2}/\d{4})\b"), ("%m/%d/%Y",)),
)
PARTIAL_DATE_CANDIDATES = (
    (re.compile(r"\b([A-Z][a-z]+\.? \d{1,2})\b"), ("%b %d", "%B %d")),
    (re.compile(r"\b(\d{1,2} [A-Z][a-z]+)\b"), ("%d %b", "%d %B")),
)


def heading_date(text, year=None):
    """Data que o heading do bloco representa, se houver alguma reconhecível.

    Sem ano no título ("Week of Dec 8"), assume o ano da semana de referência:
    o casamento só vale dentro da janela de sete dias, então a ambiguidade é
    pequena e o bloco do período continua sendo reaproveitado.
    """
    cleaned = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", text, flags=re.I)
    for pattern, formats in DATE_CANDIDATES:
        for raw in pattern.findall(cleaned):
            for fmt in formats:
                try:
                    return dt.datetime.strptime(raw.replace(".", ""), fmt).date()
                except ValueError:
                    continue
    if year:
        for pattern, formats in PARTIAL_DATE_CANDIDATES:
            for raw in pattern.findall(cleaned):
                for fmt in formats:
                    try:
                        partial = dt.datetime.strptime(raw.replace(".", ""), fmt).date()
                    except ValueError:
                        continue
                    try:
                        return partial.replace(year=year)
                    except ValueError:  # 29 de fevereiro fora de ano bissexto
                        continue
    return None


def norm(text):
    """Texto comparável: sem URL, markdown, pontuação ou caixa."""
    t = re.sub(r"https?://\S+", " ", text)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)   # [texto](url) -> texto
    t = re.sub(r"[\[\]()`*_#>|~]", " ", t)
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip().lower()


def words(text):
    return {w for w in norm(text).split() if len(w) > 2}


def is_duplicate(candidate, existing):
    """Já está na seção? Tolera reescrita, link e formatação diferentes.

    Igualdade exata é o caso comum; prefixo e sobreposição de palavras cobrem o
    bullet que o usuário reescreveu à mão (encurtou, acrescentou link, trocou a
    cauda da frase) sem reescrever o mesmo item duas vezes.
    """
    c = norm(candidate)
    if not c:
        return False
    cw = words(candidate)
    for raw in existing:
        e = norm(raw)
        if not e:
            continue
        if c == e:
            return True
        if min(len(c), len(e)) >= 20 and (c.startswith(e) or e.startswith(c)):
            return True
        ew = words(raw)
        if cw and ew and len(cw & ew) / len(cw | ew) >= 0.75:
            return True
    return False


def find_target(doc, end_date, name, append=True):
    """Onde escrever e o que já existe lá.

    Devolve dict com insert_at, delete_range, modo, relabel e existing (bullets
    já presentes na seção, para deduplicar no modo append).

    Um bloco existente vale para a semana inteira: a data dele pode ser
    qualquer dia entre quarta e terça, ou vir em outro formato. Um heading sem
    data ("Week ending on Tuesday") é o bloco do período corrente quando não há
    nenhum bloco datado daquela semana — nesse caso ele recebe a data no
    heading, para não ser reutilizado de novo na semana seguinte.
    """
    week_start, week_end = week_window(end_date)
    paras = paragraphs(doc)
    body_end = doc["body"]["content"][-1]["endIndex"] - 1

    def result(insert_at, delete_range, modo, relabel=None, existing=()):
        insert_at = min(insert_at, body_end - 1)
        return {"insert_at": insert_at, "delete_range": delete_range, "modo": modo,
                "relabel": relabel, "existing": [e for e in existing if e.strip()]}

    week_idx = None
    for i, p in enumerate(paras):
        if not WEEK_HEADING.match(p["text"]):
            continue
        found = heading_date(p["text"], week_end.year)
        if found and week_start <= found <= week_end:
            week_idx = i
            break

    relabel_range = None
    if week_idx is None:
        dateless = [
            i for i, p in enumerate(paras)
            if WEEK_HEADING.match(p["text"]) and heading_date(p["text"], week_end.year) is None
        ]
        if len(dateless) == 1:
            week_idx = dateless[0]
            # Só o texto do heading é trocado; o parágrafo (e o estilo) fica.
            relabel_range = (paras[week_idx]["start"], paras[week_idx]["end"] - 1)
    if week_idx is None:
        first_week = next(
            (i for i, p in enumerate(paras) if WEEK_HEADING.match(p["text"])),
            None,
        )
        insert_at = paras[first_week]["start"] if first_week is not None else body_end
        return result(insert_at, None, "novo bloco")

    # bloco da semana já existe: procura a seção da pessoa dentro dele
    section = None
    for i in range(week_idx + 1, len(paras)):
        p = paras[i]
        if WEEK_HEADING.match(p["text"]):
            break
        if p["style"].startswith("HEADING") and p["text"].strip().lower() == name.lower():
            section = i
            break

    if section is None:
        block_end = paras[week_idx]["end"]
        for p in paras[week_idx + 1:]:
            if WEEK_HEADING.match(p["text"]):
                break
            # Parágrafos vazios no fim do documento empurrariam o índice para o
            # fim do segmento, e inserir ali é inválido.
            if p["text"].strip() or p["bullet"]:
                block_end = p["end"]
        return result(block_end, None, "seção adicionada no bloco existente", relabel_range)

    section_end = paras[section]["end"]
    body = []
    for p in paras[section + 1:]:
        # Um bullet pode ter ficado com namedStyleType de heading (a API herda
        # o estilo ao criar a lista), então "é heading" sozinho não encerra a
        # seção: só texto de heading que não é bullet.
        if WEEK_HEADING.match(p["text"]):
            break
        if p["style"].startswith("HEADING") and not p["bullet"] and p["text"].strip():
            break
        if p["text"].strip() or p["bullet"]:
            section_end = p["end"]
            body.append(p["text"])

    if append:
        return result(section_end, None, "seção existente", relabel_range, body)
    return result(paras[section]["start"],
                  (paras[section]["start"], section_end),
                  "seção substituída", relabel_range)


def compose(title, name, bullets):
    """Monta o texto inserido e as posições relativas de cada parte."""
    parts, offsets = [], []
    cursor = 0

    def add(text, kind):
        nonlocal cursor
        offsets.append((cursor, cursor + len(text), kind))
        parts.append(text)
        cursor += len(text)

    if title:
        add(title + "\n", "heading2")
    if name:
        add(name + "\n", "heading3")
    for line in bullets:
        add(line + "\n", "bullet")
    return "".join(parts), offsets


def link_requests(text, base, line_starts):
    """Linka chaves de Jira e URLs no texto inserido."""
    reqs, covered = [], []
    for start, end in line_starts:
        segment = text[start:end]
        for match in URL.finditer(segment):
            reqs.append((base + start + match.start(), base + start + match.end(), match.group(0)))
            covered.append((start + match.start(), start + match.end()))
        for match in JIRA_KEY.finditer(segment):
            if any(a <= start + match.start() < b for a, b in covered):
                continue
            reqs.append((base + start + match.start(), base + start + match.end(),
                         JIRA + match.group(0)))
        for match in PR_REF.finditer(segment):
            if any(a <= start + match.start() < b for a, b in covered):
                continue
            repo, number = match.group(1), match.group(2)
            reqs.append((base + start + match.start(), base + start + match.end(),
                         f"https://github.com/openshift-hyperfleet/{repo}/pull/{number}"))
    return [
        {
            "updateTextStyle": {
                "range": {"startIndex": s, "endIndex": e},
                "textStyle": {"link": {"url": url}},
                "fields": "link",
            }
        }
        for s, e, url in reqs
    ]


def build_requests(doc, end_date, name, bullets, append=True):
    target = find_target(doc, end_date, name, append)
    insert_at, delete_range, modo = target["insert_at"], target["delete_range"], target["modo"]

    # No append, o que já está na seção não é reescrito: só entram bullets novos.
    if append:
        bullets = [b for b in bullets if not is_duplicate(b, target["existing"])]
    if not bullets:
        return None, modo + " (nada novo)", insert_at

    # O heading da semana só é criado com um bloco novo; o nome só quando a
    # seção ainda não existe.
    title = week_label(end_date) if modo == "novo bloco" else None
    with_name = modo in ("novo bloco", "seção adicionada no bloco existente")
    text, offsets = compose(title, name if with_name else None, bullets)

    requests = []
    if delete_range:
        requests.append({"deleteContentRange": {
            "range": {"startIndex": delete_range[0], "endIndex": delete_range[1]}
        }})
        if delete_range[0] < insert_at:
            insert_at -= delete_range[1] - delete_range[0]

    requests.append({"insertText": {"location": {"index": insert_at}, "text": text}})

    for start, end, kind in offsets:
        rng = {"startIndex": insert_at + start, "endIndex": insert_at + end}
        if kind == "heading2":
            requests.append({"updateParagraphStyle": {
                "range": rng, "paragraphStyle": {"namedStyleType": "HEADING_2"},
                "fields": "namedStyleType"}})
        elif kind == "heading3":
            requests.append({"updateParagraphStyle": {
                "range": rng, "paragraphStyle": {"namedStyleType": "HEADING_3"},
                "fields": "namedStyleType"}})

    bullet_ranges = [(s, e) for s, e, kind in offsets if kind == "bullet"]
    if bullet_ranges:
        span = {"startIndex": insert_at + bullet_ranges[0][0],
                "endIndex": insert_at + bullet_ranges[-1][1]}
        requests.append({"createParagraphBullets": {
            "range": span, "bulletPreset": "BULLET_DISC_CIRCLE_SQUARE"}})
        # createParagraphBullets herda o estilo do parágrafo em volta; sem este
        # reset os itens saem com o namedStyleType do heading acima deles.
        requests.append({"updateParagraphStyle": {
            "range": span, "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
            "fields": "namedStyleType"}})

    # Tamanhos de fonte do documento existente, aplicados explicitamente: a
    # herança do estilo nomeado não é garantida em todo render.
    for kind, style_type, drop_color in (
        ("heading2", "HEADING_2", False),
        ("heading3", "HEADING_3", False),
        ("bullet", "NORMAL_TEXT", True),
    ):
        spans = [(s, e) for s, e, k in offsets if k == kind]
        if not spans:
            continue
        text_style, fields = named_style(doc, style_type, drop_color)
        if not fields:
            continue
        requests.append({"updateTextStyle": {
            "range": {"startIndex": insert_at + spans[0][0],
                      "endIndex": insert_at + spans[-1][1]},
            "textStyle": text_style, "fields": fields}})

    requests.extend(link_requests(text, insert_at, bullet_ranges))
    return requests, modo, insert_at


# ------------------------------------------------------------------------ CLI

def read_bullets(path):
    with open(path, encoding="utf-8") as fh:
        return [re.sub(r"^\s*[-*]\s+", "", ln).rstrip() for ln in fh if ln.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["plan", "apply"])
    parser.add_argument("--end-date", help="terça que fecha a semana (AAAA-MM-DD); padrão: última terça")
    parser.add_argument("--name", default="Rafael", help="título H3 da pessoa no doc")
    parser.add_argument("--bullets", help="arquivo com os bullets aprovados (apply)")
    parser.add_argument("--dry-run", action="store_true", help="apply: só mostra as requisições")
    parser.add_argument("--replace", action="store_true",
                        help="apply: substitui a seção inteira em vez de acrescentar só o que falta")
    args = parser.parse_args()

    end = dt.date.fromisoformat(args.end_date) if args.end_date else last_tuesday()
    start, end = week_window(end)

    if args.mode == "plan":
        bullets = bullets_from_vault(start, end)
        files = [d.isoformat() for d, _ in daily_notes(start, end)]
        doc = api("GET", DOC_ID)
        target = find_target(doc, end, args.name, append=not args.replace)
        print(f"# janela: {start.isoformat()} (qua) a {end.isoformat()} (ter)")
        print(f"# notas: {', '.join(files) if files else 'nenhuma'}")
        print(f"# destino: {target['modo']} em {DOC_URL}")
        if target["relabel"]:
            print(f"# heading sem data será datado como \"{week_label(end)}\"")
        if target["delete_range"]:
            print(f"# substitui o intervalo [{target['delete_range'][0]}, {target['delete_range'][1]})")
        if target["existing"]:
            print(f"# {len(target['existing'])} bullets já presentes na seção serão preservados")
        counts = {}
        for entry in bullets:
            counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
        print("# " + " | ".join(f"{k}: {counts.get(k, 0)}"
                               for k in ("worked", "blocked", "next", "pto")))
        print("---")
        for entry in bullets:
            mark = " · manual" if entry.get("manual") else ""
            print(f"[{entry['kind']}{mark}] {entry['text']}")
        if not bullets:
            print("(nenhum bullet encontrado no vault para esta janela)")
        return

    if not args.bullets:
        sys.exit("ERRO: apply exige --bullets ARQUIVO (use plan e aprove o rascunho antes).")

    bullets = read_bullets(args.bullets)
    if not bullets:
        sys.exit("ERRO: arquivo de bullets vazio.")

    doc = api("GET", DOC_ID)

    # Heading de semana sem data: vira o bloco datado do período antes de
    # escrever, para não ser confundido com o bloco da semana seguinte.
    relabel = find_target(doc, end, args.name, append=not args.replace)["relabel"]
    if relabel:
        api("POST", f"{DOC_ID}:batchUpdate", {"requests": [
            {"deleteContentRange": {
                "range": {"startIndex": relabel[0], "endIndex": relabel[1]}}},
            {"insertText": {"location": {"index": relabel[0]}, "text": week_label(end)}},
        ]})
        doc = api("GET", DOC_ID)

    requests, modo, insert_at = build_requests(doc, end, args.name, bullets,
                                               append=not args.replace)
    if requests is None:
        print(f"OK: {modo} — nenhum bullet novo para escrever")
        print(DOC_URL)
        return

    if args.dry_run:
        print(json.dumps({"documentId": DOC_ID, "requests": requests}, indent=2, ensure_ascii=False))
        return

    api("POST", f"{DOC_ID}:batchUpdate", {"requests": requests})
    print(f"OK: {modo} (índice {insert_at})")
    print(DOC_URL)


if __name__ == "__main__":
    main()
