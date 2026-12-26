"""Telephoto guard recovery on the shared optical motor bench."""

import pytest
from test_camera_panorama_optical_navigation import Bench, ray

from toposync_ext_cameras.panorama_capture import PanoramaCaptureError


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["short", "overshoot", "unqualified", "budget", "second_short"])
async def test_telephoto_return_only_extends_a_measured_short_stop(monkeypatch, outcome):
    bench = Bench(continuous=True)
    bench.response = .20
    async with bench.context(monkeypatch) as visit:
        await visit.prepare_guard()
        await visit.outbound(ray(.029))
        assert len(bench.commands) == 1
        # Model the I2 sequence. The first return leaves about 6.5 wide pixels.
        bench.response = .35 if outcome == "overshoot" else .145
        if outcome == "budget":
            visit.navigator.maximum_commands = 2
        original_verify = visit._verify

        async def verify(*args, **kwargs):
            observation = await original_verify(*args, **kwargs)
            if len(bench.commands) == 2:
                assert observation["center_error_pixels"] == pytest.approx(6.5, abs=1)
                if outcome == "unqualified":
                    visit.navigator.trace[-1]["response_qualified"] = False
                if outcome == "second_short":
                    bench.response = .065
            return observation

        monkeypatch.setattr(visit, "_verify", verify)
        if outcome in {"budget", "second_short"}:
            with pytest.raises(PanoramaCaptureError, match="visual_navigation_budget_exhausted"):
                await visit.return_to_guard(magnification=4.4)
            assert len(bench.commands) == (2 if outcome == "budget" else 3)
            return
        returned = await visit.return_to_guard(magnification=4.4)
        assert returned["wide_return_confirmed"]
        if outcome != "short":
            assert returned["commands"] == 1
            assert len(bench.commands) == 2
            return
        assert returned["commands"] == 2
        assert returned["center_error_pixels"] * 4.4 <= 12
        assert bench.reservations == ["outbound", "return", "return"]
        assert [direction for _, direction, _ in bench.commands] == [1, -1, -1]
