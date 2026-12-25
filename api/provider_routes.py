"""Provider API routes (Phase 44): resolve GitHub URLs, collect evidence."""

from starlette.requests import Request
from starlette.responses import JSONResponse

from api.errors import error_json_response
from core.providers.base import ProviderError, ProviderKind
from core.providers.github import GitHubProvider


def _github_provider(request: Request) -> GitHubProvider:
    """Instantiate GitHubProvider from app state."""
    client = getattr(request.app.state, "github_client", None)
    return GitHubProvider(client)


async def resolve_github_url(request: Request) -> JSONResponse:
    """POST /providers/github/resolve - parse URL and fetch repository metadata."""
    try:
        body = await request.json()
    except Exception:
        return error_json_response(400, "invalid_json", "Malformed JSON request body.")
    if not isinstance(body, dict):
        return error_json_response(400, "invalid_json", "Request body must be a JSON object.")

    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        return error_json_response(400, "invalid_request", "Missing 'url' field.")

    provider = _github_provider(request)
    try:
        resource = provider.resolve_url(url.strip())
    except ProviderError as e:
        status = 400 if not e.recoverable else 503
        if e.kind == ProviderKind.GITHUB:
            code = "github_error"
        else:
            code = "provider_error"
        return error_json_response(status, code, str(e))

    return JSONResponse(
        content={
            "provider": "github",
            "resource_id": resource.resource_id,
            "display_name": resource.display_name,
            "metadata": resource.metadata,
        }
    )


async def collect_github_evidence(request: Request) -> JSONResponse:
    """POST /providers/github/collect - fetch source files from GitHub."""
    try:
        body = await request.json()
    except Exception:
        return error_json_response(400, "invalid_json", "Malformed JSON request body.")
    if not isinstance(body, dict):
        return error_json_response(400, "invalid_json", "Request body must be a JSON object.")

    resource_id = body.get("resource_id")
    ref = body.get("ref")
    if not isinstance(resource_id, str) or not resource_id.strip():
        return error_json_response(400, "invalid_request", "Missing 'resource_id'.")

    provider = _github_provider(request)
    # Reconstruct a minimal ProviderResource from the resource_id
    # In full design, the resolved resource would be stored/retrieved
    owner, repo = resource_id.split("/", 1) if "/" in resource_id else (None, None)
    if not owner or not repo:
        return error_json_response(400, "invalid_request", "Invalid resource_id format.")

    from core.providers.base import ProviderResource
    resource = ProviderResource(
        provider=ProviderKind.GITHUB,
        resource_id=resource_id,
        display_name=resource_id,
        metadata={"owner": owner, "repo": repo},
    )

    try:
        batch = provider.collect_evidence(resource, ref=ref)
    except ProviderError as e:
        status = 400 if not e.recoverable else 503
        code = "github_error" if e.kind == ProviderKind.GITHUB else "provider_error"
        return error_json_response(status, code, str(e))

    return JSONResponse(
        content={
            "provider": "github",
            "resource_id": resource_id,
            "requested_ref": batch.resolved_ref,
            "commit_sha": batch.commit_sha,
            "evidence": [
                {
                    "evidence_type": e.evidence_type,
                    "source_path": e.source_path,
                    "repo_path": e.provenance.get("repo_path"),
                    "content": e.content,
                    "provenance": e.provenance,
                }
                for e in batch.evidence
            ],
            "count": len(batch.evidence),
            "warnings": list(batch.warnings),
        }
    )
