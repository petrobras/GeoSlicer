import numpy as np
import pytest

from commons.algorithms.variogram import GeneralizedVariogram


def _samples(n=200, ndim=3):
    rng = np.random.default_rng(0)
    return rng.random((n, ndim)), rng.random(n)


@pytest.mark.parametrize("model", ["spherical", "exponential", "gaussian"])
def test_generalized_variogram_fits_named_model(model):
    coords, values = _samples()

    variogram = GeneralizedVariogram(coords, values, model=model, bin_func="even", n_lags=10)

    assert variogram._is_model_custom is False
    assert variogram._model_name == model
    assert np.all(np.isfinite(variogram.parameters))


def test_generalized_variogram_refits_each_direction():
    coords, values = _samples()
    variogram = GeneralizedVariogram(coords, values, maxlag="mean", bin_func="even", azimuth=0, dip=0, tolerance=360)

    for azimuth, dip in [(90, 0), (0, 0), (0, -90)]:
        variogram.azimuth = azimuth
        variogram.dip = dip
        variogram.tolerance = 45
        variogram.fit()

        var_range, var_sill, _ = variogram.parameters
        assert np.isfinite(var_range)
        assert np.isfinite(var_sill)
