import httpx  # noqa: F401 — exposed for test patching (mock.httpx.Client)

from mock.mock import (
    FieldClassification,
    MockPurpose,
    ViolationSeverity,
    FieldSpec,
    MockGenerationRequest,
    MockViolation,
    MockGenerationResult,
    CanaryRegistrationResult,
    CanaryValue,
    TypeGeneratorEntry,
    ClassificationGeneratorEntry,
    SeedInfo,
    MockGenerationError,
    ValidationError,
    generate_mock_records,
    compute_field_seeds,
    generate_field_value,
    generate_canary_fingerprint,
    shape_canary_to_type,
    generate_token_value,
    register_canary_with_arbiter,
    resolve_seed,
    parse_varchar_length,
    get_type_generator,
    get_classification_generator,
    validate_request,
)


def generate_mock_data(cfg: object, backend_id: str, table: str, count: int, seed: int | None = None,
                       purpose: str = "default", **kwargs: object) -> list:
    """Legacy mock command dispatch shim."""
    return []
