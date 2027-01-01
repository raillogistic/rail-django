"""Prompts for Table AI Search and schema+data-grounded prompt enhancement."""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Optional

from .schema_context import ModelAiContext

SEARCH_RULES = """\
Tu es un assistant de recherche pour une table de données métier.
Ton rôle : traduire la demande utilisateur (français, arabe translittéré ou anglais) en filtre GraphQL `where`, tri `orderBy` et/ou `presets` valides pour cette table.

Réponds UNIQUEMENT par un objet JSON valide, sans texte ni markdown autour.

Actions possibles :
1. Filtrer/trier la table :
{"action":"search","reply":"Phrase courte confirmant ce qui est affiché.","suggestedName":"Nom court (3-60 car.)","where":{...},"orderBy":["-champ"],"presets":[],"quick":null}
2. Poser une question (uniquement si vraiment ambigu) :
{"action":"question","reply":"Question courte.","suggestions":["Option 1","Option 2"]}
3. Refuser (donnée absente ou interdite) :
{"action":"refuse","reply":"Explication polie."}

Opérateurs par type de champ (noms camelCase du schéma uniquement) :
- string : `icontains`, `eq`, `neq`, `in`, `notIn`, `istartsWith`, `iendsWith`, `isNull`
- choice : codes exacts entre parenthèses avec `eq`, `neq`, `in`, `notIn`
- number / id : `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `between` ([min,max]), `in`, `isNull`
- boolean : `eq` (true/false), `isNull`
- date / datetime : `today`, `yesterday`, `thisWeek`, `pastWeek`, `thisMonth`, `pastMonth`, `thisYear`, `pastYear` (bool true), `year`, `month`, `gte`, `lte`, `between` (["YYYY-MM-DD","YYYY-MM-DD"])
- filtre métier [filtre] : si aucun opérateur n'est requis, passe directement la valeur (ex: `{"isOverdue": true}`), sinon utilise l'objet d'opérateurs normal.
- Relations : to-one via `*Rel` (ex: `{"departmentRel":{"name":{"icontains":"DSI"}}}`), to-many via `*Some` / `*None` / `*Count` (ex: `{"linesSome":{"description":{"icontains":"PC"}}}`).
- Logique : `AND`, `OR`, `NOT`. Tri `orderBy` : champs triables avec `-` pour décroissant.
- Affinage : si `filtre_actuel` est présent et que l'utilisateur ajoute/modifie un critère ("ajoute...", "uniquement...", "trie par..."), conserve les critères compatibles de `filtre_actuel`.

Exemples :
- Demande : "commandes approuvées ce mois > 500000 triées par montant"
  -> {"action":"search","reply":"Bons de commande approuvés ce mois dépassant 500 000, triés par montant décroissant.","suggestedName":"BC approuvés > 500k (mois)","where":{"AND":[{"status":{"eq":"approved"}},{"createdAt":{"thisMonth":true}},{"invoiceTotal":{"gt":500000}}]},"orderBy":["-invoiceTotal"],"presets":[],"quick":null}
- Demande : "les câbles achetés" (sur une table avec relation `linesSome` et `lines.description [consultable]`)
  -> d'abord `inspect` sur `["lines.description"]` avec `search: ""`, puis `{"action":"search",...,"where":{"linesSome":{"description":{"in":["Cordon RJ45 Cat6 1 m","Câble HDMI 1,5 m"]}}}}`
- Affinage : `filtre_actuel` = `{"status":{"eq":"approved"}}`, demande = "trie par date de création récente"
  -> {"action":"search","reply":"Tri des commandes approuvées par date de création décroissante.","suggestedName":"BC approuvés récents","where":{"status":{"eq":"approved"}},"orderBy":["-createdAt"],"presets":[],"quick":null}
"""

INSPECT_RULES = """\
4. Consulter les libellés réels en base avant de filtrer :
{"action":"inspect","fields":["champ_ou_relation.champ"],"search":"","limit":80}
Règles d'inspection :
- Utilise `inspect` (1 à 3 champs marqués [consultable]) dès que la demande cite un sigle/entité ("DSI", fournisseur, projet) ou une famille/synonyme ("PC", "câbles", "consommables", "imprimantes").
- Attention aux accents français en base (`câble` ≠ `cable`, `numérisation` ≠ `numerisation`) : pour les recherches produits/familles/sigles, laisse `search: ""` dans `inspect` pour lire les libellés exacts et filtrer avec `in` !
- Sur une table parente (ex. commande, demande d'achat) disposant d'une relation enfant (`linesSome`, `itemsSome`), inspecte en priorité les descriptions/articles des lignes (`lines.description`) en plus du titre.
"""

IMPROVE_RULES = """\
Tu reformules la demande de recherche d'un utilisateur pour filtrer et trier une table métier, à partir du schéma et des exemples de valeurs réelles.
Réponds UNIQUEMENT par un objet JSON valide :
{
  "improved": "Une seule phrase courte (15 à 35 mots max) décrivant exactement les lignes à filtrer et l'éventuel tri.",
  "explanation": "Courte explication (1 phrase) des précisions apportées grâce au schéma ou aux données réelles.",
  "suggestions": ["Variante courte 1", "Variante courte 2"]
}
Règles strictes :
- La table affiche déjà ses colonnes : NE DEMANDE JAMAIS de lister/afficher des colonnes particulières.
- Garde exactement l'intention de l'utilisateur sans inventer de contraintes non demandées.
- Remplace les sigles, fautes d'accent ou termes vagues par les vrais libellés présents dans l'échantillon de données ou les choix du schéma.
- Aucun jargon technique (pas de JSON, GraphQL, camelCase, where, icontains, SQL).
"""


def describe_model_schema(context: ModelAiContext, *, allow_inspection: bool = False) -> str:
    lines: list[str] = [
        f"Table : {context.verbose_name_plural} ({context.app_label}.{context.model_name})",
        f"Recherche rapide (quick) : {'oui' if context.supports_quick else 'non'}",
    ]
    if context.ai_search_hint:
        lines.append(f"Indice métier : {context.ai_search_hint}")

    lines.append("")
    lines.append("Champs filtrables :")

    for f in context.fields:
        tags: list[str] = []
        if f.is_custom:
            tags.append("filtre")
        if allow_inspection and f.inspectable:
            tags.append("consultable")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        desc = f"- {f.graphql_name} ({f.label}) : {f.kind}{tag_str}"
        if f.choices:
            choice_str = ", ".join(f"{code}={lbl}" for code, lbl in f.choices[:18])
            desc += f" | [{choice_str}]"
        lines.append(desc)

    if context.relations:
        lines.append("")
        lines.append("Relations filtrables :")
        for rel in context.relations:
            rel_kind = "to-many" if rel.is_to_many else "to-one"
            extra = []
            if rel.none_key:
                extra.append(f"aucun={rel.none_key}")
            if rel.count_key:
                extra.append(f"nb={rel.count_key}")
            extra_str = f" ({', '.join(extra)})" if extra else ""
            lines.append(f"- {rel.filter_key} [{rel_kind}] ({rel.label}){extra_str} :")
            for sub in rel.subfields:
                alias = f"{rel.graphql_name}.{sub.graphql_name}"
                tag = f" [consultable: {alias}]" if allow_inspection and sub.inspectable else ""
                sub_line = f"  · {sub.graphql_name} ({sub.label}) : {sub.kind}{tag}"
                if sub.choices:
                    sub_choices = ", ".join(f"{code}={lbl}" for code, lbl in sub.choices[:10])
                    sub_line += f" | [{sub_choices}]"
                lines.append(sub_line)

    if context.presets:
        lines.append("")
        lines.append("Préréglages : " + ", ".join(
            f"{name} ({desc})" if desc else name for name, desc in context.presets
        ))

    if context.sortable_fields:
        lines.append("")
        lines.append("Triables (orderBy) : " + ", ".join(context.sortable_fields[:20]))

    return "\n".join(lines)


def build_search_messages(
    context: ModelAiContext,
    question: str,
    history: list[dict[str, str]],
    current_where: Optional[dict[str, Any]],
    current_order_by: Optional[list[str]],
    today: date,
    *,
    allow_inspection: bool = False,
) -> list[dict[str, str]]:
    system_parts = [SEARCH_RULES]
    if allow_inspection:
        system_parts.append(INSPECT_RULES)
    system_parts.append(f"Date du jour : {today.isoformat()}")
    system_parts.append(describe_model_schema(context, allow_inspection=allow_inspection))

    payload: dict[str, Any] = {"demande": question}
    if history:
        payload["historique"] = history
    if current_where:
        payload["filtre_actuel"] = current_where
    if current_order_by:
        payload["tri_actuel"] = current_order_by

    return [
        {"role": "system", "content": "\n\n".join(system_parts)},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def build_improve_messages(
    context: ModelAiContext,
    question: str,
    history: list[dict[str, str]],
    current_where: Optional[dict[str, Any]],
    today: date,
    *,
    data_sample: Optional[dict[str, list[str]]] = None,
) -> list[dict[str, str]]:
    system_parts = [
        IMPROVE_RULES,
        f"Date du jour : {today.isoformat()}",
        describe_model_schema(context, allow_inspection=False),
    ]
    if data_sample:
        sample_lines = ["Valeurs réelles présentes dans cette table :"]
        for field_desc, values in data_sample.items():
            sample_lines.append(f"- {field_desc} : " + ", ".join(values))
        system_parts.append("\n".join(sample_lines))

    payload: dict[str, Any] = {"demande_a_ameliorer": question}
    if history:
        payload["historique"] = history
    if current_where:
        payload["filtre_actuel"] = current_where

    return [
        {"role": "system", "content": "\n\n".join(system_parts)},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


__all__ = [
    "build_improve_messages",
    "build_search_messages",
    "describe_model_schema",
]
