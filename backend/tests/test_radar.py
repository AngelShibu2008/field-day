"""Phase 2: GRIB2 decoding, coordinates, motion estimation, advection, nowcasts, providers, API."""

import gzip
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
import pytest

from backend.services.radar import grid, nowcast, provider
from backend.services.radar import service as radar

from .fake_radar import blob_frames, now_epoch, write_grib2
from .test_api import setup_user

VALID = datetime(2026, 11, 24, 21, 58, tzinfo=timezone.utc)


def sample_grid():
    vals = np.zeros((50, 60), np.float32)
    vals[10:20, 10:20] = 4.0
    vals[0:5, :] = -3.0  # no coverage
    vals[30, 30] = -1.0  # missing
    return vals


def test_decode_grib2_preserves_metadata_and_masks_missing(tmp_path):
    p = tmp_path / "MRMS_PrecipRate_00.00_20261124-215800.grib2.gz"
    p.write_bytes(write_grib2(sample_grid(), 40.0, 260.0, 0.01, VALID))
    g = grid.decode_grib2(p)
    assert g.values.shape == (50, 60) and g.valid_epoch == int(VALID.timestamp())
    assert g.lat0 == pytest.approx(40.0) and g.lon0 == pytest.approx(-100.0) and g.dlat == pytest.approx(0.01)
    assert np.isnan(g.values[0:5]).all() and np.isnan(g.values[30, 30])  # −3 and −1 → NaN, not 0
    assert g.values[15, 15] == pytest.approx(4.0, abs=0.01) and g.values[40, 40] == pytest.approx(0.0, abs=0.01)


def test_decode_rejects_unexpected_parameters(tmp_path):
    import eccodes

    raw = gzip.decompress(write_grib2(sample_grid(), 40.0, 260.0, 0.01, VALID))
    h = eccodes.codes_new_from_message(raw)
    eccodes.codes_set(h, "parameterNumber", 2)
    (tmp_path / "x.grib2").write_bytes(eccodes.codes_get_message(h))
    with pytest.raises(grid.RadarDecodeError):
        grid.decode_grib2(tmp_path / "x.grib2")


def test_crop_and_reprojection_coordinates():
    vals = np.zeros((400, 400), np.float32)
    lat0, lon0, d = 41.0, -97.0, 0.01
    g = grid.LatLonGrid(vals, lat0, lon0, d, d, 0)
    target_lat, target_lon = 39.5, -95.5
    r, c = round((lat0 - target_lat) / d), round((target_lon - lon0) / d)
    g.values[r, c] = 10.0  # a single wet cell at the location
    sub = grid.crop(g, target_lat, target_lon, 20)
    assert sub.lat0 >= target_lat and sub.lat_at(sub.values.shape[0] - 1) <= target_lat
    mf = grid.reproject(sub, target_lat, target_lon, 15, 1000)
    centre = mf.size // 2
    assert mf.values[centre, centre] > 0  # the wet cell lands in the centre cell
    to_xy, to_ll = grid.local_projection(target_lat, target_lon)
    x, y = to_xy.transform(target_lon + 0.1, target_lat)
    assert y == pytest.approx(0, abs=50) and x == pytest.approx(0.1 * 111320 * np.cos(np.radians(target_lat)), rel=0.01)
    lon_back, lat_back = to_ll.transform(x, y)
    assert lat_back == pytest.approx(target_lat, abs=1e-6) and lon_back == pytest.approx(target_lon + 0.1, abs=1e-6)


def test_reprojection_never_turns_missing_into_rain_or_dry():
    vals = np.full((100, 100), np.nan, np.float32)
    g = grid.LatLonGrid(vals, 40.0, -100.0, 0.01, 0.01, 0)
    mf = grid.reproject(g, 39.5, -99.5, 10, 1000)
    assert np.isnan(mf.values).all() and mf.coverage() == 0 and mf.point() is None


def test_motion_estimation_recovers_known_velocity():
    frames = blob_frames(velocity_ms=(10.0, 0.0))  # 6 km per 10 min, eastward
    m = nowcast.estimate_motion(frames)
    assert m.mean_speed_ms == pytest.approx(10.0, rel=0.25)
    assert m.mean_direction_deg == pytest.approx(90, abs=15)
    frames_n = blob_frames(velocity_ms=(0.0, 8.0), start_cell=(45, 30))  # northward
    deg = nowcast.estimate_motion(frames_n).mean_direction_deg
    assert min(deg, 360 - deg) < 15  # toward north


def test_advection_moves_the_cell_and_persistence_does_not():
    frames = blob_frames(velocity_ms=(10.0, 0.0), count=4)
    of = nowcast.optical_flow(frames, 30, 5)
    pe = nowcast.persistence(frames, 30, 5)
    peak_col = lambda a: int(np.nanargmax(np.nan_to_num(a)) % a.shape[1])  # noqa: E731
    start = peak_col(frames[-1].values)
    moved = peak_col(of.grids[-1])  # 30 min at 10 m/s = 18 km = 18 cells
    assert moved - start == pytest.approx(18, abs=5)
    assert peak_col(pe.grids[-1]) == start
    assert of.leads_min == [5, 10, 15, 20, 25, 30]


def test_arrival_time_of_an_approaching_cell():
    # cell 20 km west of the centre moving east at 10 m/s → arrives in ~33 min
    frames = blob_frames(n=61, velocity_ms=(10.0, 0.0), start_cell=(30, -8), count=4, peak=10, sigma=3)
    of = nowcast.optical_flow(frames, 60, 5)
    s = nowcast.point_summary(of, threshold=0.5)
    assert s["arrival_min"] is not None and 15 <= s["arrival_min"] <= 50
    assert nowcast.point_summary(nowcast.persistence(frames, 60, 5), 0.5)["arrival_min"] is None


def test_chronological_frames_required():
    a, b = blob_frames(count=2)
    b.valid_epoch = a.valid_epoch
    with pytest.raises(nowcast.NowcastUnavailable):
        nowcast.estimate_motion([a, b])


def test_missing_data_propagates_through_advection():
    frames = blob_frames(nan_box=(slice(0, 61), slice(0, 5)))  # western edge has no coverage
    of = nowcast.optical_flow(frames, 30, 5)
    assert np.isnan(of.grids[-1][:, :5]).any()
    s = nowcast.point_summary(of, 0.5)
    assert all(0 <= e["coverage"] <= 1 for e in s["series"])


def test_steps_ensemble_or_clean_unavailability():
    """With pySTEPS: a real stochastic ensemble (members, quantiles, member-fraction exceedance).
    Without it: a clean NowcastUnavailable. Exactly one branch runs, nothing is skipped."""
    frames = blob_frames(n=61, velocity_ms=(10.0, 0.0), start_cell=(30, 10), count=4, peak=8, sigma=5)
    try:
        import pysteps  # noqa: F401
    except ImportError:
        with pytest.raises(nowcast.NowcastUnavailable):
            nowcast.steps_ensemble(frames, 30, 5)
        return
    nc_ = nowcast.steps_ensemble(frames, 30, 6, seed=3)
    assert nc_.grids.shape == (6, 3, 61, 61) and nc_.members == 6 and nc_.leads_min == [10, 20, 30]
    s = nowcast.point_summary(nc_, 0.5)
    first = s["series"][0]
    assert first["exceedance_kind"] == "fraction of ensemble members"
    assert first["quantiles_mmh"][0] <= first["quantiles_mmh"][1] <= first["quantiles_mmh"][2]
    again = nowcast.steps_ensemble(frames, 30, 6, seed=3)
    assert np.allclose(np.nan_to_num(again.grids), np.nan_to_num(nc_.grids))  # seeded → reproducible


def test_ensemble_endpoint_computes_in_background(api, user_headers):
    import time

    frames = blob_frames(n=41, velocity_ms=(8.0, 0.0), start_cell=(20, 8), count=4, peak=8, sigma=4, start_epoch=now_epoch() - 1800)
    provider.set_provider(provider.FixtureRadarProvider(frames))
    loc, _ = setup_user(api, user_headers)
    first = api.get(f"/api/nowcast/{loc['id']}/ensemble", headers=user_headers).json()
    try:
        import pysteps  # noqa: F401
    except ImportError:
        assert first["available"] is False and "pySTEPS" in first["reason"]
        return
    assert first["available"] is False and first["computing"] is True
    for _ in range(120):
        time.sleep(0.5)
        r = api.get(f"/api/nowcast/{loc['id']}/ensemble", headers=user_headers).json()
        if r["available"]:
            break
    assert r["available"] and r["methods"]["steps"]["members"] == 20


def test_mrms_provider_lists_downloads_once_and_decodes(api, user_headers, tmp_path, monkeypatch):
    from backend.config import get_settings

    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    t0 = now_epoch() - 120
    names = []
    blobs = {}
    lat_first, lon_first = 48.5, 360 - 123.5
    for k in range(7):
        t = datetime.fromtimestamp(t0 - k * 600, timezone.utc)
        name = f"MRMS_PrecipRate_00.00_{t:%Y%m%d-%H%M%S}.grib2.gz"
        vals = np.zeros((150, 200), np.float32)
        vals[60 + k:80 + k, 90:110] = 3.0
        blobs[name] = write_grib2(vals, lat_first, lon_first, 0.01, t)
        names.append(name)
    hits = {"list": 0, "files": 0}

    def handler(req: httpx.Request):
        assert "sunpocket" in req.headers["user-agent"]
        if req.url.path.endswith("/PrecipRate/"):
            hits["list"] += 1
            return httpx.Response(200, text="".join(f'<a href="{n}">{n}</a>' for n in names))
        hits["files"] += 1
        return httpx.Response(200, content=blobs[req.url.path.rsplit("/", 1)[-1]])

    provider.set_provider(provider.MRMSProvider(httpx.MockTransport(handler)))
    loc, _ = setup_user(api, user_headers)  # fixture location 47.6, −122.3
    r = api.get(f"/api/radar/{loc['id']}", headers=user_headers).json()
    assert r["available"] and r["frame"]["coverage"] > 0.9 and r["resolution_m"] == 1000
    first_files = hits["files"]
    assert first_files == get_settings().radar_frame_count
    tl = api.get(f"/api/radar/{loc['id']}/timeline", headers=user_headers).json()
    assert hits["files"] == first_files  # no re-download of processed timestamps
    epochs = [f["valid_epoch"] for f in tl["observed"]]
    assert epochs == sorted(epochs) and all(f["observed"] for f in tl["observed"])
    assert tl["predicted"] and not any(f["observed"] for f in tl["predicted"])
    png = api.get(tl["observed"][-1]["image_url"], headers=user_headers)
    assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    nw = api.get(f"/api/nowcast/{loc['id']}", headers=user_headers).json()
    assert set(nw["methods"]) == {"persistence", "optical_flow"} and nw["observation_epoch"] == epochs[-1]
    assert "heuristic" in nw["methods"]["optical_flow"]["series"][0]["exceedance_kind"]


def test_radar_unavailable_degrades_cleanly(api, user_headers):
    loc, goal = setup_user(api, user_headers)
    r = api.get(f"/api/radar/{loc['id']}", headers=user_headers).json()
    assert r["available"] is False and "fixture" in r["reason"]
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=user_headers)
    assert plan.status_code == 201


def test_stale_or_outside_coverage(api, user_headers):
    loc, _ = setup_user(api, user_headers)

    class Loc:
        id, lat, lon = 999, 51.5, -0.1  # London: outside MRMS

    with pytest.raises(provider.RadarUnavailable, match="outside"):
        provider.MRMSProvider(httpx.MockTransport(lambda r: httpx.Response(500))).frames(None, Loc())


def test_radar_fusion_makes_imminent_wet_windows_ineligible(api, user_headers, monkeypatch):
    """A rain cell over the location right now → windows in the next ~hour become ineligible."""
    frames = blob_frames(n=61, velocity_ms=(0.0, 0.0), start_cell=(30, 30), count=3, peak=10, sigma=8,
                         start_epoch=now_epoch() - 1200)
    provider.set_provider(provider.FixtureRadarProvider(frames))
    loc, goal = setup_user(api, user_headers, start="00:00", end="23:59")
    # independent of the time of day: no daylight requirement, so windows exist in the next hour
    prefs = api.get(f"/api/locations/{loc['id']}/preferences", headers=user_headers).json()
    prefs["limits"]["require_daylight"] = False
    assert api.put(f"/api/locations/{loc['id']}/preferences", json={"limits": prefs["limits"], "preferred": prefs["preferred"]},
                   headers=user_headers).status_code == 200
    body = {"location_id": loc["id"], "goal_id": goal["id"], "limit": 500, "include_ineligible": True}
    out = api.post("/api/candidates/generate", json=body, headers=user_headers).json()["candidates"]
    soon = [c for c in out if c["features"].get("radar_p_rain") is not None]
    assert soon, "expected windows inside the radar horizon"
    assert all(c["features"]["radar_missing"] == 0 for c in soon)
    near = [c for c in soon if c["features"]["radar_weight"] > 0.6]
    for c in near:
        assert not c["eligible"] and any("radar nowcast" in v for v in c["violations"])


def test_radar_evaluation_pipeline_on_synthetic_sequence():
    """SYNTHETIC: a cell moving 10 m/s east; optical flow should beat persistence at 30+ min."""
    from backend.evaluation.radar_eval import evaluate_sequence

    frames = blob_frames(n=61, velocity_ms=(10.0, 0.0), start_cell=(30, 5), count=9, peak=8, sigma=4)
    res = evaluate_sequence(frames, 30, ["persistence", "optical_flow", "steps"])
    assert res["cases"] > 0
    pe = {r["lead_min"]: r for r in res["methods"]["persistence"]["by_lead"]}
    of = {r["lead_min"]: r for r in res["methods"]["optical_flow"]["by_lead"]}
    assert set(pe) == set(of) and 30 in of
    assert of[30]["mae"] < pe[30]["mae"] and of[30]["csi_0.5"] > pe[30]["csi_0.5"]
    for r in of.values():
        assert 0 <= r["brier_0.5"] <= 1 and (r["far_0.5"] is None or 0 <= r["far_0.5"] <= 1)
    try:
        import pysteps  # noqa: F401
    except ImportError:
        assert res["methods"]["steps"]["available"] is False


def test_radar_session_risks_per_activity(api, user_headers):
    frames = blob_frames(n=61, velocity_ms=(0.0, 0.0), start_cell=(30, 30), count=3, peak=10, sigma=8, start_epoch=now_epoch() - 1200)
    provider.set_provider(provider.FixtureRadarProvider(frames))
    h = user_headers
    loc, goal = setup_user(api, h, start="00:00", end="23:59")
    prefs = api.get(f"/api/locations/{loc['id']}/preferences", headers=h).json()
    prefs["limits"]["require_daylight"] = False
    prefs["limits"]["max_rain_chance"] = 100  # let a window be planned so we can inspect its radar risk
    api.put(f"/api/locations/{loc['id']}/preferences", json={"limits": prefs["limits"], "preferred": prefs["preferred"]}, headers=h)
    api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h)
    r = api.get(f"/api/radar/{loc['id']}/sessions", headers=h).json()
    assert r["available"]
    for s in r["sessions"]:
        assert s["activity_label"] == "Running" and s["rain_limit_pct"] == 100 and "heuristic" in s["kind"]
    tl = api.get(f"/api/radar/{loc['id']}/timeline", headers=h).json()
    assert {f["category"] for f in tl["observed"]} == {"observed"} and {f["category"] for f in tl["predicted"]} == {"deterministic"}


def test_parallel_radar_requests_ingest_each_frame_once(api, user_headers, tmp_path, monkeypatch):
    """Regression: the radar screen fires several requests at once; frames must be stored once."""
    from concurrent.futures import ThreadPoolExecutor

    from backend.config import get_settings

    monkeypatch.setattr(get_settings(), "data_dir", tmp_path)
    t0 = now_epoch() - 120
    names, blobs = [], {}
    for k in range(4):
        t = datetime.fromtimestamp(t0 - k * 600, timezone.utc)
        name = f"MRMS_PrecipRate_00.00_{t:%Y%m%d-%H%M%S}.grib2.gz"
        vals = np.zeros((150, 200), np.float32)
        vals[60 + k:80 + k, 90:110] = 3.0
        blobs[name] = write_grib2(vals, 48.5, 360 - 123.5, 0.01, t)
        names.append(name)

    def handler(req):
        if req.url.path.endswith("/PrecipRate/"):
            return httpx.Response(200, text="".join(f'<a href="{n}">{n}</a>' for n in names))
        return httpx.Response(200, content=blobs[req.url.path.rsplit("/", 1)[-1]])

    provider.set_provider(provider.MRMSProvider(httpx.MockTransport(handler)))
    loc, _ = setup_user(api, user_headers)
    paths = [f"/api/radar/{loc['id']}", f"/api/radar/{loc['id']}/timeline", f"/api/radar/{loc['id']}/motion", f"/api/nowcast/{loc['id']}"]
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda p: api.get(p, headers=user_headers), paths))
    assert all(r.status_code == 200 for r in results)
    assert all(r.json().get("available") for r in results)
