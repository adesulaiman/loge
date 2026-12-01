from unittest.mock import MagicMock, patch

from onyx.context.search.models import BaseFilters, PersonaSearchInfo
from onyx.server.features.search import api, retrieval_only
from onyx.server.features.search.models import SearchRequest
from onyx.server.settings.models import Settings

_PERSONA_INFO = PersonaSearchInfo(
    document_set_names=[],
    search_start_date=None,
    attached_document_ids=[],
    hierarchy_node_ids=[],
)


def test_llm_off_returns_results_without_an_llm() -> None:
    user = MagicMock()
    with (
        patch.object(
            api, "load_settings", return_value=Settings(search_llm_enabled=False)
        ),
        patch.object(api, "get_default_llm") as get_llm,
        patch.object(api, "retrieval_only_search") as search_without_llm,
    ):
        search_without_llm.return_value = (
            '{"results": [{"document": 1, "title": "Doc", "content": "text",'
            ' "source_type": "web"}]}'
        )
        response = api.search(
            request=SearchRequest(query="q"), user=user, db_session=MagicMock()
        )

    get_llm.assert_not_called()
    assert search_without_llm.call_args.kwargs["user"] is user
    assert [result.title for result in response.results] == ["Doc"]


def test_retrieval_applies_the_calling_user_and_filters() -> None:
    user = MagicMock()
    db_session = MagicMock()
    filters = BaseFilters(document_set=["Engineering"])
    with (
        patch.object(retrieval_only, "get_current_search_settings"),
        patch.object(retrieval_only, "get_default_document_index"),
        patch.object(retrieval_only, "search_pipeline", return_value=[]) as pipeline,
    ):
        retrieval_only.retrieve_sections("q", user, db_session, _PERSONA_INFO, filters)

    kwargs = pipeline.call_args.kwargs
    assert kwargs["user"] is user
    assert kwargs["db_session"] is db_session
    # No pre-fetched ACL: the pipeline builds it from this user.
    assert "acl_filters" not in kwargs
    assert kwargs["chunk_search_request"].user_selected_filters == filters


def test_empty_source_selection_searches_nothing() -> None:
    with patch.object(retrieval_only, "search_pipeline") as pipeline:
        sections = retrieval_only.retrieve_sections(
            "q", MagicMock(), MagicMock(), _PERSONA_INFO, BaseFilters(source_type=[])
        )

    assert sections == []
    pipeline.assert_not_called()
