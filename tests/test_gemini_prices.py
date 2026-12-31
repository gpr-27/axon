"""Gemini's current models: cached input costs a tenth, and the default model has a price."""
from axon.providers.catalog import get_preset_by_id
from axon.providers.pricing import cost_details, price_for


def test_cached_gemini_input_is_not_charged_in_full():
    usage = {"input": 1_381_958, "output": 8_724, "cache_read": 1_067_654}
    assert round(float(cost_details("gemini-3.5-flash-lite", usage, provider="gemini").cost), 4) == 0.1481      # not 0.4364


def test_every_built_in_gemini_model_has_a_price():
    assert all(price_for(m, "gemini").priced for m in get_preset_by_id("gemini").models)
