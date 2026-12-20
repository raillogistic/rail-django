"""
Instance lookup pipeline step.

Looks up existing instances for update/delete operations.
"""

from typing import Any, Optional

from ..base import OperationFilteredStep
from ..context import MutationContext
from ..utils import decode_global_id, lock_row


class InstanceLookupStep(OperationFilteredStep):
    """
    Look up existing instance for update/delete operations.

    This step retrieves the existing database instance based on the
    provided ID. It handles:
    - Direct database IDs
    - GraphQL global IDs (base64 encoded)
    - Tenant scoping if a tenant applicator is configured
    """

    # Must run before OperationGuardStep (order=25) so instance-level guards
    # receive the resolved object for update/delete operations.
    order = 24
    name = "instance_lookup"
    allowed_operations = ("update", "delete")

    def __init__(self, tenant_applicator: Optional[Any] = None):
        """
        Initialize instance lookup step.

        Args:
            tenant_applicator: Optional object with apply_tenant_scope method
        """
        self.tenant_applicator = tenant_applicator

    def execute(self, ctx: MutationContext) -> MutationContext:
        """
        Look up the instance by ID.

        Args:
            ctx: Mutation context

        Returns:
            Context with instance populated or error
        """
        if not ctx.instance_id:
            ctx.add_error("ID is required", field_name="id")
            return ctx

        queryset = ctx.model.objects.all()

        # Apply tenant scoping if available
        tenant_applicator = self.tenant_applicator or ctx.extra.get(
            "tenant_applicator"
        )
        if tenant_applicator:
            queryset = tenant_applicator.apply_tenant_scope(
                queryset,
                ctx.info,
                ctx.model,
                operation=ctx.operation,
            )

        # Try to get instance by primary key (acquire row lock only on tenant-scoped queryset)
        from django.db import connections, transaction

        lookup_qs = queryset
        try:
            db_alias = queryset.db
            if (
                transaction.get_connection(db_alias).in_atomic_block
                and connections[db_alias].features.has_select_for_update
            ):
                lookup_qs = queryset.select_for_update()
        except Exception:
            lookup_qs = queryset

        try:
            ctx.instance = lookup_qs.get(pk=ctx.instance_id)
            return ctx
        except (ValueError, ctx.model.DoesNotExist):
            pass
        except Exception:
            try:
                ctx.instance = queryset.get(pk=ctx.instance_id)
                return ctx
            except (ValueError, ctx.model.DoesNotExist):
                pass

        # Try decoding as GraphQL global ID
        _, decoded_id = decode_global_id(ctx.instance_id)
        if decoded_id != ctx.instance_id:
            try:
                ctx.instance = lookup_qs.get(pk=decoded_id)
                return ctx
            except (ValueError, ctx.model.DoesNotExist):
                pass
            except Exception:
                try:
                    ctx.instance = queryset.get(pk=decoded_id)
                    return ctx
                except (ValueError, ctx.model.DoesNotExist):
                    pass

        # Instance not found
        ctx.add_error(f"{ctx.model_name} with id {ctx.instance_id} does not exist")
        return ctx
