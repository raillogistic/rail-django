"""
GraphQL query security analyzer.
"""

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

from graphql import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLSchema,
    InlineFragmentNode,
    OperationDefinitionNode,
    VariableNode,
)

from .config import SecurityConfig, SecurityThreatLevel

logger = logging.getLogger(__name__)


@dataclass
class QueryAnalysisResult:
    """Résultat de l'analyse d'une requête."""
    complexity: int
    depth: int
    field_count: int
    operation_count: int
    has_introspection: bool
    introspection_only: bool
    has_mutations: bool
    execution_time_estimate: float
    threat_level: SecurityThreatLevel
    warnings: list[str]
    blocked_reasons: list[str]
    alias_count: int = 0


class GraphQLSecurityAnalyzer:
    """
    Analyseur de sécurité pour les requêtes GraphQL.
    """

    def __init__(self, config: SecurityConfig = None):
        """
        Initialise l'analyseur de sécurité.

        Args:
            config: Configuration de sécurité
        """
        self.config = config or SecurityConfig()
        self._field_costs = {}
        self._type_costs = {}

        # Coûts par défaut pour certains types de champs
        self._default_field_costs = {
            'id': 1,
            'createdAt': 1,
            'updatedAt': 1,
            'name': 1,
            'title': 1,
            'description': 2,
            'content': 3,
            'email': 2,
            'phone': 2,
        }

    def analyze_query(self, document: DocumentNode, schema: GraphQLSchema,
                      user=None, variables: dict = None) -> QueryAnalysisResult:
        """
        Analyse une requête GraphQL pour détecter les problèmes de sécurité.

        Args:
            document: Document GraphQL à analyser
            schema: Schéma GraphQL
            user: Utilisateur effectuant la requête
            variables: Variables de la requête

        Returns:
            Résultat de l'analyse de sécurité
        """
        start_time = time.time()

        # Initialiser le résultat
        result = QueryAnalysisResult(
            complexity=0,
            depth=0,
            field_count=0,
            operation_count=0,
            has_introspection=False,
            introspection_only=True,
            has_mutations=False,
            execution_time_estimate=0.0,
            threat_level=SecurityThreatLevel.LOW,
            warnings=[],
            blocked_reasons=[]
        )

        # Analyser chaque opération
        fragments = {
            definition.name.value: definition
            for definition in document.definitions
            if isinstance(definition, FragmentDefinitionNode)
        }

        memo: dict[tuple[str, int, str], tuple[int, int, int, int, bool, bool]] = {}
        variables_map = variables or {}

        for definition in document.definitions:
            if isinstance(definition, OperationDefinitionNode):
                result.operation_count += 1

                # Analyser le type d'opération
                op_type_value = definition.operation.value
                if op_type_value == 'mutation':
                    result.has_mutations = True

                root_type = None
                if schema is not None:
                    if op_type_value == 'query':
                        root_type = schema.query_type
                    elif op_type_value == 'mutation':
                        root_type = schema.mutation_type
                    elif op_type_value == 'subscription':
                        root_type = schema.subscription_type

                # Analyser la sélection
                self._analyze_selection_set(
                    definition.selection_set,
                    schema,
                    result,
                    depth=1,
                    parent_type=root_type,
                    fragments=fragments,
                    variables=variables_map,
                    visited_fragments=frozenset(),
                    memo=memo,
                )

        if not result.has_introspection:
            result.introspection_only = False

        # Calculer le temps d'exécution estimé
        result.execution_time_estimate = time.time() - start_time

        # Déterminer le niveau de menace
        result.threat_level = self._calculate_threat_level(result)

        # Vérifier les limites de sécurité
        self._check_security_limits(result, user)

        return result

    def _analyze_selection_set(
        self,
        selection_set,
        schema: Optional[GraphQLSchema],
        result: QueryAnalysisResult,
        depth: int,
        parent_type=None,
        fragments: Optional[dict[str, Any]] = None,
        variables: Optional[dict[str, Any]] = None,
        visited_fragments: frozenset[str] = frozenset(),
        memo: Optional[dict[tuple[str, int, str], tuple[int, int, int, int, bool, bool]]] = None,
    ):
        """
        Analyse un ensemble de sélections GraphQL avec détection de cycles et mémoïsation.
        """
        if not selection_set or not selection_set.selections:
            return

        result.depth = max(result.depth, depth)

        for selection in selection_set.selections:
            if isinstance(selection, FieldNode):
                result.field_count += 1
                if getattr(selection, "alias", None) is not None:
                    result.alias_count += 1

                if selection.name.value in ['__schema', '__type']:
                    result.has_introspection = True
                elif depth == 1:
                    result.introspection_only = False

                field_complexity = self._calculate_field_complexity(
                    selection, parent_type, depth, variables=variables
                )
                result.complexity += field_complexity

                if selection.selection_set:
                    field_type = self._get_field_type(selection, parent_type, schema)
                    self._analyze_selection_set(
                        selection.selection_set,
                        schema,
                        result,
                        depth + 1,
                        field_type,
                        fragments,
                        variables=variables,
                        visited_fragments=visited_fragments,
                        memo=memo,
                    )

            elif isinstance(selection, InlineFragmentNode):
                self._analyze_selection_set(
                    selection.selection_set,
                    schema,
                    result,
                    depth,
                    parent_type,
                    fragments,
                    variables=variables,
                    visited_fragments=visited_fragments,
                    memo=memo,
                )

            elif isinstance(selection, FragmentSpreadNode):
                frag_name = selection.name.value
                if frag_name in visited_fragments:
                    msg = f"Cycle de fragment détecté: {frag_name}"
                    if msg not in result.blocked_reasons:
                        result.blocked_reasons.append(msg)
                    continue
                if not fragments:
                    continue
                fragment = fragments.get(frag_name)
                if not fragment:
                    continue

                parent_name = str(getattr(parent_type, "name", None) or "")
                cache_key = (frag_name, depth, parent_name)
                if memo is not None and cache_key in memo:
                    cached_max_depth, c_comp, c_fields, c_aliases, c_intro, c_non_intro = memo[cache_key]
                    result.depth = max(result.depth, cached_max_depth)
                    result.complexity += c_comp
                    result.field_count += c_fields
                    result.alias_count += c_aliases
                    if c_intro:
                        result.has_introspection = True
                    if c_non_intro:
                        result.introspection_only = False
                    continue

                sub_res = QueryAnalysisResult(
                    complexity=0,
                    depth=depth,
                    field_count=0,
                    operation_count=0,
                    has_introspection=False,
                    introspection_only=True,
                    has_mutations=False,
                    execution_time_estimate=0.0,
                    threat_level=SecurityThreatLevel.LOW,
                    warnings=[],
                    blocked_reasons=[],
                    alias_count=0,
                )
                self._analyze_selection_set(
                    fragment.selection_set,
                    schema,
                    sub_res,
                    depth,
                    parent_type,
                    fragments,
                    variables=variables,
                    visited_fragments=visited_fragments | {frag_name},
                    memo=memo,
                )
                if sub_res.blocked_reasons:
                    for reason in sub_res.blocked_reasons:
                        if reason not in result.blocked_reasons:
                            result.blocked_reasons.append(reason)
                elif memo is not None:
                    memo[cache_key] = (
                        sub_res.depth,
                        sub_res.complexity,
                        sub_res.field_count,
                        sub_res.alias_count,
                        sub_res.has_introspection,
                        not sub_res.introspection_only,
                    )
                result.depth = max(result.depth, sub_res.depth)
                result.complexity += sub_res.complexity
                result.field_count += sub_res.field_count
                result.alias_count += sub_res.alias_count
                if sub_res.has_introspection:
                    result.has_introspection = True
                if not sub_res.introspection_only:
                    result.introspection_only = False

    def _calculate_field_complexity(
        self,
        field: FieldNode,
        parent_type,
        depth: int,
        variables: Optional[dict[str, Any]] = None,
    ) -> int:
        """
        Calcule la complexité d'un champ.
        """
        base_complexity = 1
        field_name = field.name.value

        # Coût de base du champ
        if field_name in self._default_field_costs:
            base_complexity = self._default_field_costs[field_name]

        # Multiplicateurs basés sur le type de champ
        multiplier = 1.0

        # Champs de connexion (pagination)
        if 'connection' in field_name.lower() or 'edges' in field_name.lower():
            multiplier *= self.config.complexity_multipliers.get('connection', 2.0)

        # Champs de liste
        if field.arguments:
            for arg in field.arguments:
                if arg.name.value in ['first', 'last', 'limit', 'perPage', 'per_page']:
                    limit_value = None
                    if isinstance(arg.value, VariableNode):
                        var_name = arg.value.name.value
                        if variables and var_name in variables:
                            try:
                                limit_value = int(variables[var_name])
                            except (TypeError, ValueError):
                                limit_value = None
                    else:
                        try:
                            limit_value = int(arg.value.value)
                        except (TypeError, ValueError, AttributeError):
                            limit_value = None
                    if limit_value is not None and limit_value > 0:
                        multiplier *= min(max(limit_value / 10, 1.0), 10.0)
                    else:
                        multiplier *= 2.0

        # Pénalité de profondeur
        depth_penalty = 1 + (depth * 0.1)

        # Champs imbriqués
        if field.selection_set:
            multiplier *= self.config.complexity_multipliers.get('nested_object', 1.5)

        return int(base_complexity * multiplier * depth_penalty)

    def _get_field_type(self, field: FieldNode, parent_type, schema: GraphQLSchema):
        """
        Récupère le type d'un champ.

        Args:
            field: Nœud de champ
            parent_type: Type parent
            schema: Schéma GraphQL

        Returns:
            Type du champ
        """
        if not parent_type or not hasattr(parent_type, 'fields'):
            return None

        field_name = field.name.value
        if field_name in parent_type.fields:
            field_def = parent_type.fields[field_name]
            return field_def.type

        return None

    def _calculate_threat_level(self, result: QueryAnalysisResult) -> SecurityThreatLevel:
        """
        Calcule le niveau de menace d'une requête.

        Args:
            result: Résultat de l'analyse

        Returns:
            Niveau de menace calculé
        """
        score = 0

        # Complexité
        if result.complexity > self.config.max_query_complexity * 0.8:
            score += 3
        elif result.complexity > self.config.max_query_complexity * 0.5:
            score += 2
        elif result.complexity > self.config.max_query_complexity * 0.3:
            score += 1

        # Profondeur
        if result.depth > self.config.max_query_depth * 0.8:
            score += 3
        elif result.depth > self.config.max_query_depth * 0.5:
            score += 2

        # Nombre de champs
        if result.field_count > self.config.max_field_count * 0.8:
            score += 2
        elif result.field_count > self.config.max_field_count * 0.5:
            score += 1

        # Introspection
        if result.has_introspection:
            score += 2

        # Mutations
        if result.has_mutations:
            score += 1

        # Déterminer le niveau
        if score >= 8:
            return SecurityThreatLevel.CRITICAL
        elif score >= 5:
            return SecurityThreatLevel.HIGH
        elif score >= 3:
            return SecurityThreatLevel.MEDIUM
        else:
            return SecurityThreatLevel.LOW

    def _check_security_limits(self, result: QueryAnalysisResult, user=None):
        """
        Vérifie les limites de sécurité et ajoute des avertissements/blocages.

        Args:
            result: Résultat de l'analyse à mettre à jour
            user: Utilisateur effectuant la requête
        """
        # Vérifier la complexité
        if self.config.enable_query_cost_analysis:
            if result.complexity > self.config.max_query_complexity:
                result.blocked_reasons.append(
                    f"Complexité de requête trop élevée: {result.complexity} > {self.config.max_query_complexity}"
                )
            elif result.complexity > self.config.max_query_complexity * 0.8:
                result.warnings.append(
                    f"Complexité de requête élevée: {result.complexity}"
                )
    
        # Vérifier la profondeur. La requête d'introspection standard (codegen, GraphiQL)
        # descend à 15 niveaux quelle que soit la limite de l'application.
        if self.config.enable_depth_limiting:
            max_depth = self.config.max_query_depth
            if result.introspection_only and self.config.enable_introspection:
                max_depth = max(max_depth, 15)
            if result.depth > max_depth:
                result.blocked_reasons.append(
                    f"Profondeur de requête trop élevée: {result.depth} > {max_depth}"
                )
            elif result.depth > max_depth * 0.8:
                result.warnings.append(
                    f"Profondeur de requête élevée: {result.depth}"
                )

        # Vérifier le nombre de champs et d'alias
        if result.field_count > self.config.max_field_count:
            result.blocked_reasons.append(
                f"Trop de champs demandés: {result.field_count} > {self.config.max_field_count}"
            )
        if result.alias_count > self.config.max_aliases:
            result.blocked_reasons.append(
                f"Trop d'alias demandés: {result.alias_count} > {self.config.max_aliases}"
            )

        # Vérifier l'introspection
        if result.has_introspection and not self.config.enable_introspection:
            if user:
                from ..rbac import role_manager
                user_roles = role_manager.get_user_roles(user)
                if not any(role in self.config.introspection_roles for role in user_roles):
                    result.blocked_reasons.append(
                        "Introspection non autorisée pour cet utilisateur"
                    )
            else:
                result.blocked_reasons.append(
                    "Introspection non autorisée"
                )

        # Vérifier le nombre d'opérations
        if result.operation_count > self.config.max_operation_count:
            result.blocked_reasons.append(
                f"Trop d'opérations: {result.operation_count} > {self.config.max_operation_count}"
            )
