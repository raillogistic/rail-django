import inspect
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from rail_django.extensions.form.extractors import (
    model_form_contract_extractor as contract_mod,
)
from rail_django.extensions.form.extractors.relation_extractor import (
    RelationExtractorMixin,
)

pytestmark = pytest.mark.unit


class _DummyRelationExtractor(RelationExtractorMixin):
    pass


def test_id_only_relation_disables_create_and_update():
    cfg = SimpleNamespace(
        style="id_only",
        connect=SimpleNamespace(enabled=True, require_permission=None),
        create=SimpleNamespace(enabled=True, require_permission=None),
        update=SimpleNamespace(enabled=True, require_permission=None),
        disconnect=SimpleNamespace(enabled=True, require_permission=None),
        set=SimpleNamespace(enabled=True, require_permission=None),
        delete=SimpleNamespace(enabled=False, require_permission=None),
        clear=SimpleNamespace(enabled=False, require_permission=None),
    )

    class _FakeMeta:
        def get_relation_config(self, _name):
            return cfg

        def is_operation_allowed(self, _name, op):
            if op in {"create", "update"}:
                return False
            return bool(getattr(getattr(cfg, op), "enabled", True))

    field = SimpleNamespace(name="supplier", null=True, field=None)
    extractor = _DummyRelationExtractor()
    policy = extractor._extract_relation_operations(
        model=MagicMock(),
        field_name="supplier",
        field=field,
        is_to_many=False,
        is_reverse=False,
        graphql_meta=_FakeMeta(),
        user=SimpleNamespace(is_authenticated=True, pk=1),
    )

    assert policy["can_connect"] is True
    assert policy["can_create"] is False
    assert policy["can_update"] is False
    assert policy["can_disconnect"] is True


def test_masked_fields_are_read_only_in_contract():
    src = inspect.getsource(contract_mod.ModelFormContractExtractor)
    assert 'is_masked = visibility in {"MASKED", "REDACTED"}' in src
    assert "or is_masked" in src


def test_pipeline_builder_resolves_model_create_update_delete_steps():
    from rail_django.generators.pipeline.base import OperationFilteredStep
    from rail_django.generators.pipeline.builder import PipelineBuilder

    class _CustomCreateStep(OperationFilteredStep):
        order = 49
        name = "custom_create_step"
        allowed_operations = ("create",)

        def execute(self, ctx):
            return ctx

    class _FakeModel:
        class GraphQLMeta:
            pipeline = SimpleNamespace(
                extra_steps=[],
                create_steps=[_CustomCreateStep],
                update_steps=[],
                delete_steps=[],
            )

    builder = PipelineBuilder()
    with patch(
        "rail_django.core.meta.get_model_graphql_meta",
        return_value=SimpleNamespace(
            pipeline_config=_FakeModel.GraphQLMeta.pipeline
        ),
    ):
        create_pipeline = builder.build_create_pipeline(_FakeModel)
        update_pipeline = builder.build_update_pipeline(_FakeModel)

    assert "custom_create_step" in create_pipeline.get_step_names()
    assert "custom_create_step" not in update_pipeline.get_step_names()
