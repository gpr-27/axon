"""Live model discovery (new models appear without an update) and deleting models from the picker."""
from __future__ import annotations

import pytest

from axon.providers import catalog, endpoints


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(catalog, "axon_config_file", lambda: path)
    monkeypatch.setattr(endpoints, "axon_config_file", lambda: path)
    monkeypatch.setattr(catalog, "_live_cache", {})
    return path


def _preset():
    return catalog.get_preset_by_id("groq")


def test_the_providers_own_list_replaces_the_built_in_one(cfg, monkeypatch):
    p = _preset()
    monkeypatch.setattr(catalog, "find_api_key", lambda names: "k")
    monkeypatch.setattr(catalog, "fetch_provider_models", lambda *a, **k: ([p.models[1], "brand/new-model-9"], 200))
    assert catalog.discover_models(p) == [p.models[1], "brand/new-model-9"]
    assert catalog.get_models_for_provider(p) == [p.models[1], "brand/new-model-9"]      # the retired ones are gone
    endpoints.add_models(p.id, ["my/custom"])
    assert catalog.get_models_for_provider(p)[0] == "my/custom"                          # what the user saved stays


def test_another_key_reads_the_list_again_and_a_failure_is_not_retried_at_once(cfg, monkeypatch):
    p, calls, key = _preset(), [], ["one"]
    answers = {"one": (["model-one"], 200), "two": (["model-two"], 200), "bad": (None, 401)}
    monkeypatch.setattr(catalog, "find_api_key", lambda names: key[0])
    monkeypatch.setattr(catalog, "fetch_provider_models", lambda preset, k, *a, **kw: calls.append(k) or answers[k])
    for k, want in (("one", ["model-one"]), ("two", ["model-two"]), ("bad", [])):
        key[0] = k
        assert catalog.discover_models(p) == want and catalog.discover_models(p) == want
    assert calls == ["one", "two", "bad"]                       # each key asked once
    assert catalog.get_models_for_provider(p) == p.models       # nothing read with this key: the built-in list


def test_a_retired_default_gives_way_to_a_listed_model(cfg, monkeypatch):
    p = _preset()
    assert catalog.default_among(p, None) == p.default_model == catalog.default_among(p, ["x", p.default_model])
    assert catalog.default_among(p, ["brand/new-model-9"]) == "brand/new-model-9"


def test_a_model_set_for_your_own_endpoint_stays_listed(cfg):
    endpoints.apply_endpoint_overrides({"my-gw": {"base_url": "https://gw.example.com/v1", "model": "mine"}})
    try:
        p = catalog.get_preset_by_id("my-gw")
        assert catalog.offered_models(p, ["other"]) == ["mine", "other"] and catalog.default_among(p, ["other"]) == "mine"
    finally:
        endpoints.apply_endpoint_overrides({})


def test_a_model_only_the_provider_lists_stays_on_that_provider(cfg, monkeypatch):
    from types import SimpleNamespace
    from axon.providers.registry import preset_for_model_switch
    p = _preset()
    s = SimpleNamespace(provider="groq", base_url=p.base_url)
    assert preset_for_model_switch("brand/new-model-9", s).id == "openrouter"
    monkeypatch.setattr(catalog, "find_api_key", lambda names: "k")
    monkeypatch.setattr(catalog, "fetch_provider_models", lambda *a, **k: (["brand/new-model-9"], 200))
    catalog.discover_models(p)
    assert preset_for_model_switch("brand/new-model-9", s).id == "groq"


def test_a_good_key_is_not_refused_because_the_built_in_model_retired(monkeypatch):
    import httpx
    from axon.providers import verifier
    asked = []
    monkeypatch.setattr(verifier, "fetch_provider_models", lambda *a, **k: (["brand/new-model-9"], 200))
    monkeypatch.setattr(httpx, "post", lambda url, json, **k: asked.append(json["model"]) or httpx.Response(200, json={}))
    assert verifier.verify_api_key(_preset(), "gsk_real_looking") == (True, "OK")
    assert verifier.verify_api_key(_preset(), "gsk_real_looking", model="chosen/by-me") == (True, "OK")
    assert asked == ["brand/new-model-9", "chosen/by-me"]
    # Google lists models it has closed to new keys: the key is fine, a model the user typed is still reported
    gone = {"error": {"message": "This model is no longer available to new users."}}
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(404, json=gone))
    ok, msg = verifier.verify_api_key(_preset(), "gsk_real_looking")
    assert ok and "brand/new-model-9" in msg
    assert verifier.verify_api_key(_preset(), "gsk_real_looking", model="chosen/by-me")[0] is False


def test_models_that_do_not_chat_are_left_out():
    drop = ("aqa", "gemini-4-live", "lyria-4", "nano-banana-pro-preview", "genie-4", "deep-research-preview-04-2026", "gemini-decision-2", "gemini-omni-1.2-flash")
    keep = ("gemini-3.8-flash", "gemini-4-argon", "gemma-4-31b-it", "deepseek-v4.1-flash", "gpt-6-astra", "claude-opus-5-5", "olive-7b")
    assert not any(map(catalog.is_chat_model_id, drop)) and all(map(catalog.is_chat_model_id, keep))


def test_discovery_without_key_or_failure_keeps_built_in_list(cfg, monkeypatch):
    p = _preset()
    monkeypatch.setattr(catalog, "find_api_key", lambda names: None)
    assert catalog.discover_models(p) == []
    assert catalog.get_models_for_provider(p) == p.models


def test_delete_custom_model_forgets_it(cfg):
    p = _preset()
    endpoints.add_models(p.id, ["my/custom"])
    assert "my/custom" in catalog.get_models_for_provider(p)
    assert endpoints.delete_model(p.id, "my/custom") == "removed"
    assert "my/custom" not in catalog.get_models_for_provider(p)
    assert endpoints.saved_models(p.id) == []


def test_delete_builtin_model_hides_it_and_unhide_restores(cfg):
    p = _preset()
    first = p.models[0]
    assert endpoints.delete_model(p.id, first) in ("hidden", "removed")
    assert first not in catalog.get_models_for_provider(p)
    assert endpoints.unhide_model(p.id, first) is True
    assert first in catalog.get_models_for_provider(p)
