from __future__ import annotations

import asyncio
import types

import pytest

from astrbot_plugin_activemessage import core as core_module
from astrbot_plugin_activemessage.core import ActiveMessageCore
from astrbot_plugin_activemessage.model_picker import (
    ModelListError,
    command_arg,
    list_models,
    parse_price_list,
    pick_model,
)


class _Config(dict):
    saved = 0

    def save_config(self):
        self.saved += 1


def _core(rules=""):
    core = ActiveMessageCore.__new__(ActiveMessageCore)
    core.config = _Config(proactive_model_rules=rules)
    return core


def test_set_and_reset_only_touch_own_line():
    core = _core("111 a\n222 [按次] b")
    core.set_user_model("111", "c d")
    assert core.user_model("111") == "c d"
    assert core.user_model(222) == "[按次] b"
    core.set_user_model("111")
    assert core.config["proactive_model_rules"] == "222 [按次] b"
    assert core.config.saved == 2


def test_model_only_applies_to_private_chat():
    core = _core("111 a")
    assert core._model_kwargs("qq:FriendMessage:111") == {"model": "a"}
    assert core._model_kwargs("qq:FriendMessage:222") == {}
    assert core._model_kwargs("qq:GroupMessage:111") == {}


def test_billing_uses_overridden_model(monkeypatch):
    charged, called = [], []

    class Client:
        async def charge(self, **kwargs):
            charged.append(kwargs["model"])
            return True, None, {}

    class Provider:
        provider_config = {"id": "default-id"}

        async def text_chat(self, **kwargs):
            called.append(kwargs.get("model"))

    monkeypatch.setitem(
        core_module._ledger_sys.modules,
        "astrbot_ledger",
        types.SimpleNamespace(client=Client()),
    )
    for extra in ({"model": "a"}, {}):
        asyncio.run(
            core_module._ledger_billed_chat(Provider(), "1", "proactive", prompt="x", **extra)
        )
    assert charged == ["a", "default-id"]
    assert called == ["a", None]


def test_pick_model():
    models = ["GPT-5", "gemini-pro", "gemini-flash"]
    assert pick_model("2", models)[0] == "gemini-pro"
    assert pick_model("gpt-5", models)[0] == "GPT-5"
    assert pick_model("flash", models)[0] == "gemini-flash"
    assert pick_model("gemini", models) == (None, ["gemini-pro", "gemini-flash"])
    assert pick_model("0", models) == (None, [])
    assert pick_model("4", models) == (None, [])
    assert command_arg("/Amodel  [按次] a", "amodel") == "[按次] a"


def test_parse_price_list_formats():
    text = """{
    gemini-4-argon-x": 0.25,
      "gemini-4-carbon": 0.35,
    [按次]gemini-4-neon 0.15
    neon-b：￥0.2/次
    llama:7
    gemini-3.5
    "a": 1, "b": 2}
    }"""
    assert parse_price_list(text) == [
        ("gemini-4-argon-x", "0.25"),
        ("gemini-4-carbon", "0.35"),
        ("[按次]gemini-4-neon", "0.15"),
        ("neon-b", "0.2"),
        ("llama:7", ""),
        ("gemini-3.5", ""),
        ("a", "1"),
        ("b", "2"),
    ]


class _Provider:
    def __init__(self, models):
        self.models = models

    async def get_models(self):
        if self.models is None:
            raise RuntimeError("offline")
        return self.models


@pytest.mark.parametrize("prefix", ["", "[按次]"])
def test_list_models_matches_per_call_or_plain_name(prefix):
    provider = _Provider(
        ["carbon", "[build]carbon", "[按次]carbon-low", "[按次]carbon"]
        + ["neon", "[build]neon", "[按次]neon-low"]
        + ["[build]argon", "argon-low", "[按次]argon-low"]
    )
    allowed = f"{prefix}carbon 0.35\n{prefix}neon 0.15\n{prefix}argon 0.15\n[build]carbon 1"
    models, prices, missing = asyncio.run(list_models(provider, allowed))
    assert models == ["[按次]carbon", "neon"]
    assert prices == {"[按次]carbon": "0.35", "neon": "0.15"}
    assert missing == [f"{prefix}argon", "[build]carbon"]


def test_list_models_without_allowed_returns_everything():
    provider = _Provider(["a", "[build]a"])
    assert asyncio.run(list_models(provider)) == (provider.models, {}, [])


@pytest.mark.parametrize("models", [None, ["other"]])
def test_list_models_reports_failure(models):
    with pytest.raises(ModelListError):
        asyncio.run(list_models(_Provider(models), "carbon 1"))
