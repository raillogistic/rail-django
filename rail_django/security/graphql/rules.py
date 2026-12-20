"""
GraphQL security validation rules.
"""

import logging
from typing import Optional
from graphql import DocumentNode, GraphQLError, ValidationRule
from graphql.validation import ValidationContext

from .analyzer import GraphQLSecurityAnalyzer

logger = logging.getLogger(__name__)


class QueryComplexityValidationRule(ValidationRule):
    """
    Règle de validation pour la complexité des requêtes.
    """

    analyzer: Optional[GraphQLSecurityAnalyzer] = None

    def __init__(
        self,
        context: ValidationContext,
        analyzer: Optional[GraphQLSecurityAnalyzer] = None,
    ):
        """
        Initialise la règle de validation (compatible graphql-core v3).
        """
        super().__init__(context)
        self.analyzer = (
            analyzer
            or getattr(type(self), "analyzer", None)
            or GraphQLSecurityAnalyzer()
        )

    def enter_document(self, node: DocumentNode, *args):
        """
        Valide le document lors de l'entrée.
        """
        context = self.context or (args[0] if args else None)
        if not isinstance(context, ValidationContext):
            return

        schema = context.schema
        user = getattr(context, 'user', None)

        try:
            result = self.analyzer.analyze_query(node, schema, user)

            # Bloquer si nécessaire
            if result.blocked_reasons:
                for reason in result.blocked_reasons:
                    context.report_error(GraphQLError(reason))

            # Logger les avertissements
            for warning in result.warnings:
                logger.warning(f"Avertissement de sécurité GraphQL: {warning}")

        except Exception as e:
            logger.error(f"Erreur lors de l'analyse de sécurité: {e}")
            context.report_error(GraphQLError("Erreur d'analyse de sécurité"))
