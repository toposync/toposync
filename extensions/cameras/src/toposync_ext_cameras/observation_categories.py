"""Shared labels for camera observations, independent of the installed detector."""

from typing import Annotated

from pydantic import AfterValidator, StrictStr


DEFAULT_OBSERVATION_MODEL_ID = "rfdetr_det_medium"
DEFAULT_AREA_CATEGORIES = ("person", "dog", "cat")


def normalize_categories(labels: list[str]) -> list[str]:
    """Keep detector order. An empty selection retains the caller's semantics."""
    normalized = {}
    for raw in labels:
        label = raw.strip().lower()
        if not label or len(label) > 64 or not raw.isprintable():
            raise ValueError("Expected a printable category of 1 to 64 characters")
        normalized[label] = None
    return list(normalized)


ObservationCategories = Annotated[list[StrictStr], AfterValidator(normalize_categories)]
