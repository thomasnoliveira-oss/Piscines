#!/usr/bin/env python3
"""
Scraper des horaires/tarifs de piscines pour piscines-clisson.
Lit pools_config.json, va chercher chaque page officielle, en extrait le
contenu principal et écrit le résultat dans data/pools.json.

Deux stratégies d'extraction coexistent :

1. Générique (trafilatura) pour les sites dont la structure se prête à une
   extraction par mots-clés de titres (Vertou, Vallet/Loroux).

2. Dédiée (BeautifulSoup, sur le HTML brut) pour les sites où l'approche
   générique s'est révélée peu fiable en production :
   - piscines-aquaval.fr (Clisson / Aigrefeuille) : les deux piscines
     partagent les mêmes pages horaires/tarifs, avec plusieurs tableaux non
     étiquetés par période. On suit les titres H2/H3/H4 dans l'ORDRE DU
     DOCUMENT pour savoir, à chaque tableau rencontré, à quelle piscine il
     appartient (fiable), et on ne tente PAS de deviner automatiquement la
     période (scolaire / petites vacances / été) de chaque tableau quand le
     site ne l'indique pas clairement : plutôt que d'afficher une donnée
     possiblement fausse, on affiche le tableau tel quel avec le contexte de
     titre trouvé (s'il y en a un), et on NE MET PAS À JOUR le planning
     structuré (schedule) pour ces deux piscines — il reste figé sur la
     dernière version vérifiée manuellement, jusqu'à une meilleure méthode.
   - sopool.fr (Goulaine) : un bandeau de consentement cookies a fini par
     être choisi comme "contenu principal" par l'extraction générique. On
     cible maintenant directement les titres "Horaires", "PISCINE" et
     "ACTIVITÉS PISCINE" dans le HTML, en filtrant explicitement tout bloc
     qui ressemble à un texte de consentement cookies.

Conçu pour être tolérant aux pannes : si un site est injoignable, change de
structure, ou si le planning jour-par-jour ne peut pas être extrait avec
confiance, on GARDE les dernières infos connues plutôt que d'écraser avec du
vide/incomplet, et on marque le statut correspondant pour que la page web
affiche un avertissement.
"""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests
import trafilatura
from bs4 import BeautifulSoup

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "pools_config.json"
OUTPUT_PATH = ROOT / "data" / "pools.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.5",
}
TIMEOUT = 25
MAX_CHARS = 6000

DAY_KEYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
DAY_ALIASES = {
    "lundi": "lundi", "lun": "lundi",
    "mardi": "mardi", "mar": "mardi",
    "mercredi": "mercredi", "mer": "mercredi",
    "jeudi": "jeudi", "jeu": "jeudi",
    "vendredi": "vendredi", "ven": "vendredi",
    "samedi": "samedi", "sam": "samedi",
    "dimanche": "dimanche", "dim": "dimanche",
}
DAY_TOKEN_RE = re.compile(
    r"\b(lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|lun|mar|mer|jeu|ven|sam|dim)\b\.?",
    re.IGNORECASE,
)
COOKIE_MARKERS = [
    "gérer le consentement", "notre site utilise des cookies",
    "stockage ou l'accès technique", "consentement aux cookies",
    "accepter les cookies", "{vendor_count}", "{title}",
]

AQUAVAL_HORAIRES_URL = "https://www.piscines-aquaval.fr/nos-piscines/nos-piscines/les-horaires"
AQUAVAL_TARIFS_URL = "https://www.piscines-aquaval.fr/nos-piscines/nos-piscines/tarifs"
SOPOOL_HOME_URL = "https://www.sopool.fr/"
SOPOOL_TARIFS_URL = "https://www.sopool.fr/tarifs"

_html_cache: dict[str, str | None] = {}
_extract_cache: dict[str, str | None] = {}


def fetch_html(url: str) -> str | None:
    if url in _html_cache:
        return _html_cache[url]
    html = None
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            html = resp.text
            break
        except Exception as exc:  # noqa: BLE001
            print(f"  [!] tentative {attempt + 1} échouée pour {url}: {exc}", file=sys.stderr)
    _html_cache[url] = html
    return html


def extract_markdown(url: str) -> str | None:
    if url in _extract_cache:
        return _extract_cache[url]
    html = fetch_html(url)
    if not html:
        _extract_cache[url] = None
        return None
    text = trafilatura.extract(
        html,
        output_format="markdown",
        include_tables=True,
        include_links=False,
        include_images=False,
        favor_recall=True,
        url=url,
    )
    _extract_cache[url] = text
    return text


def is_cookie_block(text: str) -> bool:
    low = text.lower()
    return any(m.lower() in low for m in COOKIE_MARKERS)


def heading_level(line: str) -> int:
    m = re.match(r"^(#{1,6})\s", line.strip())
    return len(m.group(1)) if m else 0


def find_section(text: str, keywords: list[str]) -> str | None:
    """Retourne le bloc de texte markdown démarrant à la première ligne de
    titre contenant l'un des mots-clés, jusqu'au prochain titre de niveau
    égal ou supérieur (ou la fin du texte)."""
    if not text or not keywords:
        return None
    lines = text.splitlines()
    start = None
    start_level = None
    for i, line in enumerate(lines):
        lvl = heading_level(line)
        if lvl and any(kw.lower() in line.lower() for kw in keywords):
            start, start_level = i, lvl
            break
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        lvl = heading_level(lines[j])
        if lvl and lvl <= start_level:
            end = j
            break
    return "\n".join(lines[start:end]).strip()


def split_combined(text: str) -> tuple[str, str]:
    """Pour une page qui mélange horaires + tarifs (ex: Vertou), coupe au
    premier titre contenant 'tarif'."""
    if not text:
        return "", ""
    lines = text.splitlines()
    cut = None
    for i, line in enumerate(lines):
        if heading_level(line) and "tarif" in line.lower():
            cut = i
            break
    if cut is None:
        return text.strip(), ""
    return "\n".join(lines[:cut]).strip(), "\n".join(lines[cut:]).strip()


def truncate(text: str) -> str:
    if not text:
        return text
    if len(text) <= MAX_CHARS:
        return text
    return text[:MAX_CHARS].rstrip() + "\n\n… *(texte tronqué, voir le site officiel pour le détail complet)*"


# ---------------------------------------------------------------------------
# Extraction dédiée par HTML brut (BeautifulSoup), pour les sites où
# l'extraction générique (trafilatura) s'est montrée peu fiable.
# ---------------------------------------------------------------------------

BLOCK_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6", "table", "p", "li"]


def _is_heading(tag) -> int:
    """Renvoie le niveau (1-6) si `tag` est un titre, sinon 0."""
    if tag.name and len(tag.name) == 2 and tag.name[0] == "h" and tag.name[1].isdigit():
        return int(tag.name[1])
    return 0


def _table_to_markdown(table_tag) -> str:
    rows = []
    for tr in table_tag.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells]
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def _flat_blocks(html: str):
    soup = BeautifulSoup(html, "html.parser")
    return soup.find_all(BLOCK_TAGS)


def extract_by_heading(html: str, match_fn) -> str | None:
    """Trouve le premier titre dont le texte satisfait `match_fn`, et
    renvoie tout le contenu (tableaux, paragraphes, sous-titres) jusqu'au
    prochain titre de niveau égal ou supérieur. Filtre les blocs qui
    ressemblent à un bandeau de cookies."""
    blocks = _flat_blocks(html)
    start_idx = None
    start_level = None
    for i, b in enumerate(blocks):
        lvl = _is_heading(b)
        if lvl and match_fn(b.get_text(strip=True)):
            start_idx, start_level = i, lvl
            break
    if start_idx is None:
        return None

    out = []
    for b in blocks[start_idx + 1:]:
        lvl = _is_heading(b)
        if lvl and lvl <= start_level:
            break
        if b.name == "table":
            md = _table_to_markdown(b)
            if md and not is_cookie_block(md):
                out.append(md)
        elif lvl:
            txt = b.get_text(strip=True)
            if txt and not is_cookie_block(txt):
                out.append(f"**{txt}**")
        else:
            txt = b.get_text(" ", strip=True)
            if txt and len(txt) < 500 and not is_cookie_block(txt):
                out.append(txt)
    return "\n\n".join(out).strip() or None


def extract_aquaval_pool(html: str, my_keywords: list[str], other_keywords: list[str]) -> str | None:
    """Parcourt la page (qui couvre DEUX piscines) dans l'ordre du document
    et ne garde que les tableaux/paragraphes qui suivent un titre
    mentionnant cette piscine, jusqu'au prochain titre mentionnant l'AUTRE
    piscine. Un titre partagé (mentionnant les deux) s'applique aux deux.
    Les titres qui ne mentionnent ni l'une ni l'autre (ex: une période, une
    fermeture exceptionnelle) sont gardés comme simple contexte affiché
    au-dessus du tableau suivant, sans être interprétés comme une période
    fiable à 100%."""
    blocks = _flat_blocks(html)
    out = []
    active = False
    pending_context = None

    def matches(text: str, kws: list[str]) -> bool:
        tl = text.lower()
        return any(kw.lower() in tl for kw in kws)

    for b in blocks:
        lvl = _is_heading(b)
        if lvl:
            text = b.get_text(strip=True)
            has_mine = matches(text, my_keywords)
            has_other = matches(text, other_keywords)
            if has_mine:
                active = True
                pending_context = None
            elif has_other:
                active = False
            else:
                pending_context = text
            continue
        if not active:
            continue
        if b.name == "table":
            md = _table_to_markdown(b)
            if not md or is_cookie_block(md):
                continue
            if pending_context:
                out.append(f"**{pending_context}**\n{md}")
                pending_context = None
            else:
                out.append(md)
        else:
            txt = b.get_text(" ", strip=True)
            if txt and len(txt) < 400 and not is_cookie_block(txt):
                out.append(txt)
    return "\n\n".join(out).strip() or None


def extract_sopool_horaires(html: str) -> str | None:
    # Exact-case match: the site has both an uppercase "HORAIRES" teaser
    # heading (not the real content) and a mixed-case "Horaires" heading
    # that precedes the actual schedule tables. Case-insensitive matching
    # would grab the teaser instead.
    return extract_by_heading(html, lambda t: t.strip() == "Horaires")


def extract_sopool_tarifs(html: str) -> str | None:
    parts = []
    for match in ("piscine", "activités piscine"):
        section = extract_by_heading(html, lambda t, m=match: t.strip().lower() == m)
        if section:
            parts.append(section)
    return "\n\n".join(parts).strip() or None


# ---------------------------------------------------------------------------
# Extraction du planning structuré (tableau jour par jour) — utilisée
# uniquement pour les sites dont le texte isolé est fiable (pas Aquaval).
# ---------------------------------------------------------------------------

def classify_period(heading_text: str) -> list[str]:
    h = heading_text.lower()
    keys = []
    is_ete = "été" in h or "ete" in h or "grandes vacances" in h
    is_scolaire = "scolaire" in h
    is_petites = ("vacances" in h and not is_ete) or "petites vacances" in h
    if is_ete:
        keys.append("ete")
    if is_scolaire:
        keys.append("scolaire")
    if is_petites and not is_ete:
        keys.append("petites_vacances")
    return keys


def split_into_subsections(text: str) -> list[tuple[str, str]]:
    if not text:
        return []
    lines = text.splitlines()
    idx = [i for i, line in enumerate(lines) if heading_level(line)]
    subs = []
    for k, i in enumerate(idx):
        end = idx[k + 1] if k + 1 < len(idx) else len(lines)
        heading = re.sub(r"^#+\s*", "", lines[i]).strip()
        content = "\n".join(lines[i + 1:end]).strip()
        subs.append((heading, content))
    return subs


def parse_day_token(token: str) -> str | None:
    t = token.strip().lower().rstrip(".")
    return DAY_ALIASES.get(t)


def expand_day_spec(spec: str) -> list[str]:
    spec = spec.strip()
    days: list[str] = []
    range_match = re.match(
        r"^\s*(lun\w*|mar\w*|mer\w*|jeu\w*|ven\w*|sam\w*|dim\w*)\s*-\s*"
        r"(lun\w*|mar\w*|mer\w*|jeu\w*|ven\w*|sam\w*|dim\w*)\s*$",
        spec, re.IGNORECASE,
    )
    if range_match:
        d1 = parse_day_token(range_match.group(1)[:3])
        d2 = parse_day_token(range_match.group(2)[:3])
        if d1 and d2:
            i1, i2 = DAY_KEYS.index(d1), DAY_KEYS.index(d2)
            if i1 <= i2:
                return DAY_KEYS[i1:i2 + 1]
    parts = re.split(r",|\bet\b|&", spec, flags=re.IGNORECASE)
    for p in parts:
        m = DAY_TOKEN_RE.search(p)
        if m:
            d = parse_day_token(m.group(1))
            if d and d not in days:
                days.append(d)
    return days


DAY_LINE_RE = re.compile(
    r"^[\s\-\*\|]*\**([A-Za-zÀ-ÿ,&\s\-]{3,40}?)\**\s*[:\|]\s*\**(.+?)\**\s*\|?\s*$"
)


def parse_schedule_days(block_text: str) -> tuple[dict[str, str], int]:
    result: dict[str, str] = {}
    if not block_text:
        return result, 0
    for raw_line in block_text.splitlines():
        line = raw_line.strip()
        if not line or heading_level(line):
            continue
        if re.match(r"^\|?\s*:?-{2,}:?\s*\|", line):
            continue
        m = DAY_LINE_RE.match(line)
        if not m:
            continue
        day_spec, value = m.group(1), m.group(2)
        if not DAY_TOKEN_RE.search(day_spec):
            continue
        value = value.strip().strip("|").strip()
        if not value:
            continue
        for d in expand_day_spec(day_spec):
            result[d] = value
    return result, len(result)


def extract_schedule(section_text: str) -> dict:
    schedule: dict[str, dict[str, str]] = {}
    confidence: dict[str, int] = {}
    if not section_text:
        return {"periods": schedule, "confidence": confidence}

    subs = split_into_subsections(section_text)
    candidates = subs if subs else [("scolaire", section_text)]

    for heading, content in candidates:
        keys = classify_period(heading) if subs else ["scolaire"]
        if not keys:
            continue
        days, n = parse_schedule_days(content)
        if n < 4:
            continue
        for key in keys:
            if key not in schedule or n >= confidence.get(key, 0):
                schedule[key] = days
                confidence[key] = n

    return {"periods": schedule, "confidence": confidence}


# ---------------------------------------------------------------------------


def get_section_for(pool: dict, field: str) -> tuple[str | None, bool]:
    """Retourne (texte_isolé_pour_cette_piscine, ok) pour 'horaires' ou
    'tarifs'. Route vers l'extraction dédiée pour Aquaval / SoPool, sinon
    vers l'extraction générique (trafilatura)."""
    url = pool[f"{field}_url"]

    if url == AQUAVAL_HORAIRES_URL or url == AQUAVAL_TARIFS_URL:
        html = fetch_html(url)
        if html is None:
            return None, False
        section = extract_aquaval_pool(html, pool["split_keywords"], pool["other_pool_keywords"])
        return section, section is not None

    if url == SOPOOL_HOME_URL and field == "horaires":
        html = fetch_html(url)
        if html is None:
            return None, False
        section = extract_sopool_horaires(html)
        return section, section is not None

    if url == SOPOOL_TARIFS_URL and field == "tarifs":
        html = fetch_html(url)
        if html is None:
            return None, False
        section = extract_sopool_tarifs(html)
        return section, section is not None

    other_url = pool["tarifs_url"] if field == "horaires" else pool["horaires_url"]
    if url == other_url:
        full = extract_markdown(url)
        if full is None:
            return None, False
        horaires_txt, tarifs_txt = split_combined(full)
        return (horaires_txt if field == "horaires" else tarifs_txt), True

    full = extract_markdown(url)
    if full is None:
        return None, False

    split_kw = pool.get("split_keywords") or []
    if split_kw:
        section = find_section(full, split_kw)
        if section:
            return section, True
        note = (
            "\n\n*(Cette page officielle regroupe plusieurs piscines ; "
            "je n'ai pas réussi à isoler automatiquement la section de "
            "celle-ci — voici la page complète, vérifie le bon paragraphe.)*"
        )
        return full.strip() + note, True

    return full.strip(), True


# Piscines pour lesquelles on ne régénère PAS le planning structuré
# automatiquement (ambiguïté trop forte sur site source) : le tableau de
# synthèse reste figé sur la dernière version vérifiée manuellement, tant
# qu'une méthode plus sûre n'est pas en place.
SCHEDULE_FROZEN_IDS = {"clisson", "aigrefeuille"}


def main() -> None:
    pools_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    previous = {}
    if OUTPUT_PATH.exists():
        try:
            prev_data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
            previous = {p["id"]: p for p in prev_data.get("pools", [])}
        except Exception as exc:  # noqa: BLE001
            print(f"[!] impossible de lire l'ancien data/pools.json: {exc}", file=sys.stderr)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results = []
    any_error = False

    for pool in sorted(pools_config, key=lambda p: p["priority"]):
        print(f"-> {pool['name']} ({pool['ville']})")
        horaires_section, ok_h = get_section_for(pool, "horaires")
        tarifs_section, ok_t = get_section_for(pool, "tarifs")

        prev = previous.get(pool["id"], {})
        status = "ok" if (ok_h and ok_t) else ("partiel" if (ok_h or ok_t) else "erreur")
        if status != "ok":
            any_error = True
            print(f"   [!] statut={status} — on garde les anciennes infos si besoin", file=sys.stderr)

        if pool["id"] in SCHEDULE_FROZEN_IDS:
            schedule = prev.get("schedule", {})
            schedule_status = "figé (vérification manuelle)"
        else:
            schedule_result = extract_schedule(horaires_section) if ok_h else {"periods": {}, "confidence": {}}
            new_periods = schedule_result["periods"]
            prev_schedule = prev.get("schedule", {})
            schedule_status = "ok"
            if len(new_periods) >= 2:
                schedule = new_periods
            elif prev_schedule:
                schedule = prev_schedule
                schedule_status = "stale"
            else:
                schedule = new_periods
                schedule_status = "incomplet"

        entry = {
            "id": pool["id"],
            "name": pool["name"],
            "ville": pool["ville"],
            "priority": pool["priority"],
            "phone": pool.get("phone", ""),
            "adresse": pool.get("adresse", ""),
            "official_url": pool["official_url"],
            "horaires_url": pool["horaires_url"],
            "tarifs_url": pool["tarifs_url"],
            "status": status,
            "schedule_status": schedule_status,
            "last_checked": now,
            "last_success": now if status == "ok" else prev.get("last_success"),
            "horaires_text": truncate(horaires_section) if ok_h else prev.get("horaires_text", ""),
            "tarifs_text": truncate(tarifs_section) if ok_t else prev.get("tarifs_text", ""),
            "schedule": schedule,
        }
        results.append(entry)

    output = {
        "generated_at": now,
        "any_error": any_error,
        "pools": results,
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nOK — écrit dans {OUTPUT_PATH} (any_error={any_error})")


if __name__ == "__main__":
    main()
