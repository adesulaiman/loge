"""Search with no LLM calls: hybrid retrieval and section merging only."""

from sqlalchemy.orm import Session

from onyx.context.search.models import (
    BaseFilters,
    ChunkSearchRequest,
    InferenceSection,
    PersonaSearchInfo,
)
from onyx.context.search.pipeline import merge_individual_chunks, search_pipeline
from onyx.db.models import User
from onyx.db.search_settings import get_current_search_settings
from onyx.document_index.factory import get_default_document_index
from onyx.tools.tool_implementations.utils import (
    convert_inference_sections_to_llm_string,
)

# No LLM selects results here, so the cap keeps the response small.
MAX_RETRIEVAL_ONLY_SECTIONS = 10


def retrieve_sections(
    query: str,
    user: User,
    db_session: Session,
    persona_search_info: PersonaSearchInfo,
    filters: BaseFilters,
) -> list[InferenceSection]:
    """Return the top sections that `user` can access, best retrieval score first."""
    # An empty source list selects nothing, but retrieval reads it as "no filter".
    if filters.source_type is not None and len(filters.source_type) == 0:
        return []

    search_settings = get_current_search_settings(db_session)
    chunks = search_pipeline(
        chunk_search_request=ChunkSearchRequest(
            query=query, user_selected_filters=filters
        ),
        document_index=get_default_document_index(search_settings, None),
        user=user,
        persona_search_info=persona_search_info,
        db_session=db_session,
    )
    return merge_individual_chunks(chunks)[:MAX_RETRIEVAL_ONLY_SECTIONS]


def retrieval_only_search(
    query: str,
    user: User,
    db_session: Session,
    persona_search_info: PersonaSearchInfo,
    filters: BaseFilters,
) -> str:
    """Return results in the same JSON shape that SearchTool produces."""
    results_json, _ = convert_inference_sections_to_llm_string(
        top_sections=retrieve_sections(
            query, user, db_session, persona_search_info, filters
        ),
        include_document_id=False,
        include_link=True,
    )
    return results_json
