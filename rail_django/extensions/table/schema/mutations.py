"""Table v3 mutation definitions."""

import graphene

from .inputs import BulkEditInput, ExecuteTableActionInput
from .types import BulkEditResultType, TableActionResultType
from ..assistant.schema import TableAiImproveMutation, TableAiSearchMutation
from ..services.action_executor import execute_table_action
from ..services.bulk_edit import apply_bulk_edit


class ExecuteTableActionMutation(graphene.Mutation):
    class Arguments:
        input = ExecuteTableActionInput(required=True)

    Output = TableActionResultType

    def mutate(self, info, input):
        return execute_table_action(
            input, user=getattr(info.context, "user", None), info=info
        )


class TableMutations(graphene.ObjectType):
    executeTableAction = ExecuteTableActionMutation.Field()
    executeBulkEdit = graphene.Field(
        BulkEditResultType,
        input=BulkEditInput(required=True),
    )
    tableAiSearch = TableAiSearchMutation.Field()
    tableAiImprove = TableAiImproveMutation.Field()

    def resolve_executeBulkEdit(self, info, input):
        return apply_bulk_edit(
            app=input["app"],
            model=input["model"],
            row_ids=input["rowIds"],
            changes=input["changes"] or {},
            user=getattr(info.context, "user", None),
            info=info,
        )
