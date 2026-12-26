"""Capabilities required for the observation graph during a rolling upgrade."""
from importlib.util import find_spec


def camera_observations_available() -> bool:
    # Check the whole graph before advertising any automatic recipe. Imports
    # inside an installed capability must still surface genuine setup failures.
    return all(find_spec(f"toposync_ext_cameras.{module}") is not None for module in (
        "observation_categories", "visit_lifecycle", "processing.mapped_detection",
    ))
