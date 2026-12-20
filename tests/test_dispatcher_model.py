"""The dispatcher's own model and effort (dispatcher_model, dispatcher_effort)."""

import json
import os
import unittest

from crewdesk import cli
from crewdesk.adapters.claude_cli import ClaudeCliAdapter
from crewdesk.engine.log import read_log
from crewdesk.engine.loop import Engine
from crewdesk.engine.workspace import NoSnapshots
from crewdesk.engine.prompts import describe_record
from crewdesk.protocol import Member, ProtocolError, RunConfig
from crewdesk.settings import Settings, load_settings, save_settings, template
from loop_support import LoopTestCase, assign, finish, team
from support import all_levels_here, fake_command
from test_cli import SETTINGS, CliTestCase


def team_with_models(**config_extra) -> RunConfig:
    base = team(write_approval="off")
    members = tuple(Member(**dict(vars(m), model=model, effort=effort))
                    for m, (model, effort) in zip(base.members, [
                        ("big", "high"), ("ann-model", None), (None, None), (None, None)]))
    return RunConfig(dispatcher=base.dispatcher, members=members, roles=base.roles,
                     playbook=base.playbook, guards=base.guards, **config_extra)


class DispatcherModelTests(LoopTestCase):
    def test_dispatcher_turns_use_their_own_model_and_work_keeps_the_members(self):
        config = team_with_models(dispatcher_model="small", dispatcher_effort="low")
        # Work given to lead runs on the same scripted adapter, so its replies
        # (plain text) sit in the script right after the decisions.
        engine = self.start(assign("lead", "read", "plan", "plan it yourself"), "lead's plan",
                            assign("ann", "edit", "write", "write it"),
                            assign("lead", "read", "review", "review it", model="other"),
                            "looks fine", finish(), config=config)
        self.assertEqual(engine.advance(), "finished")
        dispatch = [t for t in self.dispatcher.turns if t.role == "dispatcher"]
        work = [t for t in self.dispatcher.turns if t.role != "dispatcher"]
        self.assertEqual({(t.model, t.effort) for t in dispatch}, {("small", "low")})
        self.assertEqual([(t.role, t.model, t.effort) for t in work],
                         [("plan", "big", "high"), ("review", "other", "high")])
        ann = self.members["ann"].turns[0]
        self.assertEqual((ann.model, ann.effort), ("ann-model", None))
        self.assertIn("your own dispatcher turns use model small, effort low",
                      self.dispatcher.prompts[0])
        shown = describe_record(engine.records[1])["what"]
        self.assertIn("dispatcher: lead (its own turns: model small, effort low)", shown)
        self.assert_replays()

    def test_unset_falls_back_to_the_member_one_field_at_a_time(self):
        engine = self.start(finish(), config=team_with_models(dispatcher_effort="low"))
        engine.advance()
        self.assertEqual((self.dispatcher.turns[0].model, self.dispatcher.turns[0].effort),
                         ("big", "low"))

    def test_both_unset_is_the_old_behaviour(self):
        engine = self.start(finish(), config=team_with_models())
        engine.advance()
        self.assertEqual((self.dispatcher.turns[0].model, self.dispatcher.turns[0].effort),
                         ("big", "high"))
        self.assertNotIn("your own dispatcher turns", self.dispatcher.prompts[0])
        self.assertNotIn("dispatcher_model", read_log(engine.log.path).records[1].data["config"])

    def test_recorded_in_the_run_config_and_used_after_resume(self):
        config = team_with_models(dispatcher_model="small")
        engine = self.start(assign("ann", "edit", "write"), config=config)
        engine.advance()
        logged = read_log(engine.log.path).records[1].data["config"]
        self.assertEqual(logged["dispatcher_model"], "small")
        self.assertNotIn("dispatcher_effort", logged)
        self.assertEqual(RunConfig.from_json(logged), config)
        engine = self.resume()
        self.dispatcher.add(finish())
        engine.advance()
        self.assertEqual(self.dispatcher.turns[-1].model, "small")
        self.assert_replays()

    def test_unknown_effort_is_refused_by_the_adapter_before_starting(self):
        claude = all_levels_here(ClaudeCliAdapter)(fake_command("fake_claude"))
        config = RunConfig(**dict(vars(team()), dispatcher_effort="loud"))
        adapters = self.adapters()
        adapters["lead-tool"] = claude
        engine = Engine.start(self.runs_dir, "task", config, adapters, self.workdir,
                              run_id="run-1", fsync=False, workspace=NoSnapshots())
        self.engine = engine
        self.assertEqual(engine.advance(), "waiting")
        pause = engine.state.pending
        self.assertEqual(pause.kind, "dispatcher_error")
        self.assertIn("does not accept effort 'loud'", pause.reason)
        self.assertEqual(engine.state.assignments["a1"].events, 1)  # only the refusal
        self.assert_replays()


class RunConfigTests(unittest.TestCase):
    def test_old_configs_without_the_fields_load(self):
        old = team().to_json()
        self.assertNotIn("dispatcher_model", old)
        config = RunConfig.from_json(old)
        self.assertIsNone(config.dispatcher_model)
        self.assertIsNone(config.dispatcher_effort)
        self.assertEqual(config.dispatcher_turn_model(), (None, None))

    def test_invalid_values(self):
        for value, message in (("", "must not be empty"), (5, "expected a string")):
            with self.subTest(value=value):
                with self.assertRaises(ProtocolError) as ctx:
                    RunConfig.from_json(dict(team().to_json(), dispatcher_effort=value))
                self.assertIn(message, str(ctx.exception))


class SettingsTests(CliTestCase):
    def test_settings_carry_them_into_the_run_config(self):
        settings = Settings.from_json(dict(SETTINGS, dispatcher_model="small",
                                           dispatcher_effort="low"))
        config = settings.run_config()
        self.assertEqual((config.dispatcher_model, config.dispatcher_effort), ("small", "low"))
        path = os.path.join(self.tmp, "s.json")
        save_settings(settings, path)
        self.assertEqual(load_settings(path), settings)

    def test_new_settings_files_show_the_keys(self):
        obj = template(found=["claude-cli"]).to_json()
        self.assertIn("dispatcher_model", obj)
        self.assertIsNone(obj["dispatcher_effort"])

    def test_invalid_values_are_settings_errors(self):
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(dict(SETTINGS, dispatcher_model=""), f)
        code, out = self.crewdesk("run", "--project", self.workdir, "task")
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("dispatcher_model: must not be empty", out)


if __name__ == "__main__":
    unittest.main()
