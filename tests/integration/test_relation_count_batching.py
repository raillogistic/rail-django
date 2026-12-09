"""
Relation ``*Count`` fields on list/page queries load in one grouped query per field.
"""

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext

from rail_django.testing import RailGraphQLTestClient, build_schema
from test_app.models import Attachment, Category, Comment, Post, Tag

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

PAGE_QUERY = """
query {
  postPage(page: 1, perPage: 20, orderBy: ["id"]) {
    items { id tagsCount commentsCount attachmentsCount }
  }
}
"""


@pytest.fixture
def gql_client():
    harness = build_schema(
        schema_name="test_relation_counts", apps=["test_app", "rail_django"]
    )
    user = get_user_model().objects.create_superuser(
        username="counts_admin", email="counts@example.com", password="pass12345"
    )
    return RailGraphQLTestClient(
        harness.schema, schema_name="test_relation_counts", user=user
    )


def _seed_posts(count: int) -> list[Post]:
    category = Category.objects.create(name="Counts")
    tags = [Tag.objects.create(name=f"tag-{i}") for i in range(3)]
    post_type = ContentType.objects.get_for_model(Post)
    posts = []
    for index in range(count):
        post = Post.objects.create(title=f"post-{index}", category=category)
        post.tags.set(tags[: index % 4])
        for n in range(index % 3):
            Comment.objects.create(post=post, content=f"c{n}")
        for n in range(index % 2):
            Attachment.objects.create(
                name=f"a{n}", content_type=post_type, object_id=post.pk
            )
        posts.append(post)
    return posts


def _execute(gql_client, query):
    with CaptureQueriesContext(connection) as queries:
        result = gql_client.execute(query)
    assert result.get("errors") is None, result.get("errors")
    return result["data"], len(queries.captured_queries)


def test_page_counts_match_per_row_counts(gql_client):
    posts = _seed_posts(6)

    data, _ = _execute(gql_client, PAGE_QUERY)

    items = data["postPage"]["items"]
    assert [int(item["id"]) for item in items] == [post.pk for post in posts]
    for item, post in zip(items, posts):
        assert item["tagsCount"] == post.tags.count()
        assert item["commentsCount"] == post.comments.count()
        assert item["attachmentsCount"] == post.attachments.count()


def test_page_count_queries_do_not_grow_with_rows(gql_client):
    _seed_posts(2)
    _, small_page_queries = _execute(gql_client, PAGE_QUERY)

    _seed_posts(10)
    _, large_page_queries = _execute(gql_client, PAGE_QUERY)

    assert large_page_queries == small_page_queries


def test_reverse_many_to_many_count_on_list(gql_client):
    posts = _seed_posts(5)
    tags = list(Tag.objects.order_by("id"))

    data, _ = _execute(gql_client, "query { tagList { id postsCount } }")

    counts = {int(item["id"]): item["postsCount"] for item in data["tagList"]}
    assert counts == {tag.pk: tag.posts.count() for tag in tags}
    assert sum(counts.values()) == sum(post.tags.count() for post in posts)
