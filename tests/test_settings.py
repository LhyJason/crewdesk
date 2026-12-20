"""The settings file, the data folder and the run configuration."""

import json
import os
import unittest
from unittest import mock

from crewdesk.adapters.claude_cli import ClaudeCliAdapter
from crewdesk.adapters.dsh_cli import DshCliAdapter
from crewdesk.adapters.openai_compatible import OpenAICompatibleAdapter
from crewdesk.protocol import (
    Billing,
    GuardSettings,
    Level,
    Member,
    ProtocolError,
    Role,
    RunConfig,
)
from crewdesk.settings import (
    BUILTIN_CLI,
    DEFAULT_ROLES,
    TEMPLATE_ADAPTERS,
    VENDOR_ADAPTER,
    VENDOR_NONE,
    VENDOR_SET,
    AdapterSpec,
    Settings,
    SettingsError,
    adapter_defaults,
    build_adapter,
    data_home,
    load_settings,
    save_settings,
    template,
    template_skipped,
)
from loop_support import team
from support import TempDirTestCase

MEMBERS = [
    {"id": "claude", "adapter": "claude-cli", "ceiling": "read", "billing": "subscription",
     "vendor": "anthropic"},
    {"id": "ds", "adapter": "deepseek-api", "ceiling": "chat", "billing": "api",
     "budget": {"usd": 2, "tokens": 500000},
     "price": {"input_per_mtok": 0.3, "output_per_mtok": 1.2}},
]
ADAPTERS = {"deepseek-api": {"type": "openai-compatible", "base_url": "https://example.invalid/v1",
                             "model": "m", "key_env": "EXAMPLE_API_KEY"}}


def settings_json(**overrides):
    obj = {"version": 1, "dispatcher": "claude", "members": MEMBERS, "adapters": ADAPTERS}
    obj.update(overrides)
    return obj


class SettingsFileTests(TempDirTestCase):
    def test_round_trip_and_defaults(self):
        settings = Settings.from_json(settings_json())
        self.assertEqual(settings.roles, DEFAULT_ROLES)
        self.assertEqual(settings.guards, GuardSettings())
        self.assertEqual(settings.guards.write_approval, "first")
        path = os.path.join(self.tmp, "home", "settings.json")
        save_settings(settings, path)
        self.assertEqual(load_settings(path), settings)
        with open(path, "rb") as f:
            self.assertNotIn(b"\r\n", f.read())

    def test_run_config_needs_a_chosen_dispatcher(self):
        settings = Settings.from_json(settings_json(dispatcher=None))
        with self.assertRaises(SettingsError) as ctx:
            settings.run_config()
        self.assertIn("no dispatcher is chosen", str(ctx.exception))
        self.assertEqual(settings.run_config("ds").dispatcher, "ds")

    def test_invalid_settings(self):
        cases = {
            "unknown field": (settings_json(theme="dark"), "unknown field(s): theme"),
            "key in adapter": (settings_json(adapters={"x": dict(ADAPTERS["deepseek-api"],
                                                                 api_key="sk-x")}),
                               "unknown field(s): api_key"),
            "key value as env name": (settings_json(adapters={"deepseek-api": dict(
                ADAPTERS["deepseek-api"], key_env="sk-abc123-not-a-name")}),
                "never the key itself"),
            "dispatcher not a member": (settings_json(dispatcher="nobody"), "is not a member"),
            "dispatcher may not edit": (settings_json(dispatcher_level="edit"), "read-only"),
            "unknown adapter": (settings_json(members=[dict(MEMBERS[0], adapter="nope")]),
                                "neither built in"),
            "bad guard": (settings_json(guards={"write_approval": "never"}), "write_approval"),
            "bad version": (settings_json(version=2), "expected 1"),
            "duplicate member": (settings_json(members=[MEMBERS[0], MEMBERS[0]]), "duplicate"),
        }
        for name, (obj, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises((ProtocolError, SettingsError)) as ctx:
                    Settings.from_json(obj)
                self.assertIn(message, str(ctx.exception))

    def test_cache_prices(self):
        # cached_input_per_mtok and cache_write_per_mtok: optional,
        # only with both other prices, each a number >= 0; they round-trip.
        def with_price(price, **member):
            return settings_json(members=[MEMBERS[0], dict(MEMBERS[1], price=price, **member)])

        full = {"input_per_mtok": 0.3, "output_per_mtok": 1.2, "cached_input_per_mtok": 0.006,
                "cache_write_per_mtok": 0}
        ds = Settings.from_json(with_price(full)).members[1]
        self.assertEqual((ds.price_in, ds.price_out, ds.price_cached, ds.price_cache_write),
                         (0.3, 1.2, 0.006, 0))
        self.assertEqual(ds.to_json()["price"], full)
        settings = Settings.from_json(with_price(full))
        self.assertEqual(Settings.from_json(json.loads(json.dumps(settings.to_json()))), settings)
        old = Settings.from_json(settings_json()).members[1]
        self.assertEqual((old.price_cached, old.price_cache_write), (None, None))
        self.assertEqual(old.to_json()["price"], MEMBERS[1]["price"])
        # A subscription member may keep a dollar budget and prices: they
        # have no effect, but old settings files still load.
        Settings.from_json(with_price(full, billing="subscription"))
        cases = {
            "cached without the others": ({"cached_input_per_mtok": 0.1},
                                          "price.input_per_mtok: required"),
            "write without output": ({"input_per_mtok": 1, "cache_write_per_mtok": 1},
                                     "price.output_per_mtok: required"),
            "negative": (dict(full, cached_input_per_mtok=-0.1),
                         "price.cached_input_per_mtok: must be >= 0, got -0.1"),
            "negative write": (dict(full, cache_write_per_mtok=-1),
                               "price.cache_write_per_mtok: must be >= 0, got -1"),
            "not a number": (dict(full, cached_input_per_mtok="0.1"),
                             "price.cached_input_per_mtok: expected a number, got string"),
            "a bool": (dict(full, cache_write_per_mtok=True),
                       "price.cache_write_per_mtok: expected a number"),
            "misspelt": (dict(full, cache_read_per_mtok=0.1), "unknown field(s): cache_read_per_mtok"),
        }
        for name, (price, message) in cases.items():
            with self.subTest(name):
                with self.assertRaises((ProtocolError, SettingsError)) as ctx:
                    Settings.from_json(with_price(price))
                self.assertIn(message, str(ctx.exception))
        with self.assertRaises(ProtocolError) as ctx:
            Member(id="x", name="X", adapter="a", ceiling=Level.READ, billing=Billing.API,
                   price_cached=0.1)
        self.assertIn("member.price: cached_input_per_mtok needs input_per_mtok and "
                      "output_per_mtok too", str(ctx.exception))

    def test_load_reports_the_file(self):
        path = os.path.join(self.tmp, "settings.json")
        with self.assertRaises(SettingsError) as ctx:
            load_settings(path)
        self.assertIn("crewdesk init", str(ctx.exception))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings_json(theme="x"), f)
        with self.assertRaises(SettingsError) as ctx:
            load_settings(path)
        self.assertIn(path, str(ctx.exception))

    def test_adapters_are_built_from_the_settings(self):
        settings = Settings.from_json(settings_json(adapters=dict(
            ADAPTERS, **{"dsh-cli": {"type": "dsh-cli", "key_env": "OTHER_KEY"}}),
            members=MEMBERS + [{"id": "dsh", "adapter": "dsh-cli", "ceiling": "edit",
                                "billing": "api"}]))
        adapters = settings.build_adapters()
        self.assertIsInstance(adapters["claude-cli"], ClaudeCliAdapter)
        self.assertIsInstance(adapters["deepseek-api"], OpenAICompatibleAdapter)
        self.assertEqual(adapters["deepseek-api"].id, "deepseek-api")
        self.assertIsInstance(adapters["dsh-cli"], DshCliAdapter)
        self.assertEqual(adapters["dsh-cli"].key_env, "OTHER_KEY")

    def test_template_starts_read_only_without_a_dispatcher(self):
        settings = template(found=["claude-cli", "dsh-cli"])
        self.assertIsNone(settings.dispatcher)
        self.assertEqual([m.ceiling for m in settings.members], [Level.READ, Level.READ])
        self.assertEqual([m.vendor for m in settings.members], ["anthropic", "deepseek"])
        Settings.from_json(json.loads(json.dumps(settings.to_json())))

    def test_template_adds_every_verified_tool_on_path(self):
        # Every built-in tool is "on PATH": codex-cli (read
        # and run verified on a real model) is in TEMPLATE_ADAPTERS too, so
        # init adds all four and skips none.
        with mock.patch("crewdesk.settings.shutil.which", lambda exe: "/usr/bin/" + exe):
            settings = template()
            skipped = template_skipped()
        self.assertEqual([m.adapter for m in settings.members],
                         ["claude-cli", "agy-cli", "dsh-cli", "codex-cli"])
        self.assertEqual(skipped, [])
        codex = settings.members[-1]
        self.assertEqual((codex.id, codex.vendor, codex.billing.value, codex.ceiling),
                         ("codex", "openai", "subscription", Level.READ))
        Settings.from_json(json.loads(json.dumps(settings.to_json())))
        # Only codex on PATH: it alone is added.
        with mock.patch("crewdesk.settings.shutil.which",
                        lambda exe: "/usr/bin/codex" if exe == "codex" else None):
            self.assertEqual([m.id for m in template().members], ["codex"])
        with mock.patch("crewdesk.settings.shutil.which", lambda exe: None):
            self.assertEqual(template().members, ())
            self.assertEqual(template_skipped(), [])
        # A name left out of TEMPLATE_ADAPTERS is still skipped and reported.
        with mock.patch("crewdesk.settings.TEMPLATE_ADAPTERS",
                        frozenset({"claude-cli", "agy-cli", "dsh-cli"})), \
                mock.patch("crewdesk.settings.shutil.which", lambda exe: "/usr/bin/" + exe):
            self.assertEqual([m.adapter for m in template().members],
                             ["claude-cli", "agy-cli", "dsh-cli"])
            self.assertEqual(template_skipped(), ["codex-cli"])

    def test_template_adapters_all_declare_a_level(self):
        # The one switch for the template: a name may go into TEMPLATE_ADAPTERS
        # only once its adapter declares a level (verified on a real model)
        # on some platform. codex-cli declares read and run on Linux,
        # so it is in.
        self.assertLessEqual(TEMPLATE_ADAPTERS, set(BUILTIN_CLI))
        for name in BUILTIN_CLI:
            declared = any(build_adapter(AdapterSpec(name, name)).VERIFIED_LEVELS.values())
            with self.subTest(name):
                if name in TEMPLATE_ADAPTERS:
                    self.assertTrue(declared, f"{name} is in the template but declares no level")
        self.assertIn("codex-cli", TEMPLATE_ADAPTERS)
        self.assertEqual(TEMPLATE_ADAPTERS, frozenset(BUILTIN_CLI))

    def test_data_home(self):
        self.assertEqual(data_home({"CREWDESK_HOME": self.tmp}), self.tmp)
        self.assertEqual(data_home({}), os.path.join(os.path.expanduser("~"), ".crewdesk"))


class RunConfigTests(unittest.TestCase):
    def test_round_trip(self):
        config = team(max_total_usd=3.5, different_vendor_review=True)
        self.assertEqual(RunConfig.from_json(json.loads(json.dumps(config.to_json()))), config)

    def test_role_lookup_by_alias(self):
        config = team()
        self.assertEqual(config.role("审查").id, "review")
        self.assertEqual(config.role(" Review ").id, "review")
        self.assertIsNone(config.role("design"))

    def test_invalid(self):
        base = team()
        with self.assertRaises(ProtocolError):
            RunConfig(dispatcher="nobody", members=base.members)
        with self.assertRaises(ProtocolError):
            RunConfig(dispatcher="lead", members=base.members, dispatcher_level=Level.RUN)
        with self.assertRaises(ProtocolError):
            RunConfig(dispatcher="lead", members=base.members,
                      roles=(Role("a", "x", aliases=("b",)), Role("b", "y")))
        with self.assertRaises(ProtocolError):
            GuardSettings(identical_assignments=1)


class VendorDefaultTests(unittest.TestCase):
    """A member that names no vendor is used with its adapter type's default
    (the vendor `crewdesk init` writes); a vendor written in the file wins;
    an openai-compatible member has none. The page shows which, since its
    form has no box for the vendor."""

    def settings(self, members, **extra):
        return Settings.from_json(settings_json(members=members, **extra))

    def test_adapter_defaults(self):
        for name, (_, _, vendor, billing) in BUILTIN_CLI.items():
            self.assertEqual(adapter_defaults(name), {"billing": billing, "vendor": vendor})
        self.assertEqual(adapter_defaults("codex-cli"), {"billing": "subscription", "vendor": "openai"})
        self.assertEqual(adapter_defaults("openai-compatible"), {"billing": "api", "vendor": None})
        # The template agrees: init writes the same billing and vendor.
        for m in template(found=list(BUILTIN_CLI)).members:
            self.assertEqual((m.billing.value, m.vendor),
                             (adapter_defaults(m.adapter)["billing"], adapter_defaults(m.adapter)["vendor"]))

    def test_where_the_vendor_comes_from(self):
        members = [
            {"id": "claude", "adapter": "claude-cli", "ceiling": "read", "billing": "subscription"},
            {"id": "mine", "adapter": "my-codex", "ceiling": "read", "billing": "subscription"},
            {"id": "own", "adapter": "codex-cli", "ceiling": "read", "billing": "subscription",
             "vendor": "someone"},
            {"id": "ds", "adapter": "deepseek-api", "ceiling": "chat", "billing": "api"},
        ]
        adapters = dict(ADAPTERS, **{"my-codex": {"type": "codex-cli", "command": ["codex2"]}})
        settings = self.settings(members, adapters=adapters)
        got = {m.id: settings.vendor_of(m) for m in settings.members}
        self.assertEqual(got, {"claude": ("anthropic", VENDOR_ADAPTER), "mine": ("openai", VENDOR_ADAPTER),
                               "own": ("someone", VENDOR_SET), "ds": (None, VENDOR_NONE)})
        # The settings keep what the file says (nothing is written back).
        self.assertEqual([m.vendor for m in settings.members], [None, None, "someone", None])
        self.assertNotIn("vendor", settings.to_json()["members"][0])
        # A run gets the vendor it is used with.
        config = settings.run_config()
        self.assertEqual([config.member(i).vendor for i in ("claude", "mine", "own", "ds")],
                         ["anthropic", "openai", "someone", None])

    def test_the_review_rule_and_the_dispatcher_see_the_default(self):
        from crewdesk.engine.guards import _independent
        from crewdesk.engine.prompts import _member_line
        from crewdesk.engine.log import RunState
        members = [
            {"id": "claude", "adapter": "claude-cli", "ceiling": "read", "billing": "subscription"},
            {"id": "codex", "adapter": "codex-cli", "ceiling": "read", "billing": "subscription"},
            {"id": "claude2", "adapter": "claude-cli", "ceiling": "read", "billing": "subscription"},
            {"id": "ds", "adapter": "deepseek-api", "ceiling": "chat", "billing": "api"},
        ]
        config = self.settings(members, guards={"different_vendor_review": True}).run_config()
        self.assertEqual(_independent(config, "codex", "claude"), (True, ""))
        ok, why = _independent(config, "claude2", "claude")
        self.assertFalse(ok)
        self.assertIn("both from anthropic", why)
        ok, why = _independent(config, "ds", "claude")
        self.assertFalse(ok)
        self.assertIn("vendor of 'ds' is not set", why)
        line = _member_line(config, RunState(), config.member("codex"), {})
        self.assertIn("vendor: openai", line)


if __name__ == "__main__":
    unittest.main()
