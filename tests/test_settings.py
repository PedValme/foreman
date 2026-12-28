"""The settings page's side: what it reads, writing nothing, and the three settings it may change, each from a closed
list."""
import json
import os
import types
from unittest import mock

import unittest

import test_act
from test_notify import NotifyCtx
from foreman import act, board, commands, gate, grants, notify, panel_api, pipeline, read, review, running

SID = test_act.SID
CONFIG = {"model": {"provider": "acme", "default": "writer-1"},
          "fallback_providers": [{"provider": "other", "model": "reader-2"}]}


class Ctx(NotifyCtx):
    """Hermes's context with settings, a model to ask and the capabilities for it."""

    def __init__(self, settings=None, **kw):
        super().__init__(settings, **kw)
        self.saved = []
        self.llm = types.SimpleNamespace(complete_structured=self.never)

    def never(self, **_kwargs):
        raise AssertionError("a model was asked")

    def has_capability(self, _name):
        return True

    def set_config(self, key, value):
        self.saved.append((key, value))
        super().set_config(key, value)


class SettingsCase(test_act.Actions):
    def setUp(self):
        super().setUp()
        pipeline.SETTINGS_OVERRIDE = None
        self.config = dict(CONFIG)
        self._review, self._task = review._CTX, (review._TASK_REGISTERED, review._TASK_DEFAULTS)
        review._TASK_REGISTERED = False
        patch = mock.patch.object(review, "hermes_config", lambda: self.config)
        patch.start()
        self.addCleanup(patch.stop)
        self.use(Ctx())

    def tearDown(self):
        review._CTX = self._review
        review._TASK_REGISTERED, review._TASK_DEFAULTS = self._task
        super().tearDown()

    def use(self, ctx):
        self.ctx = ctx
        board._CTX = review._CTX = ctx
        return ctx

    def ask(self):
        got = read.rpc({"what": "settings", "cwd": self.root}, session_id=SID)
        return json.loads(json.dumps(got))

    def set(self, key, value):
        return self.click("set", key=key, value=value)[1]


for _name in [n for n in dir(test_act.Actions) if n.startswith("test_")]:
    setattr(SettingsCase, _name, None)


class Reading(SettingsCase):
    def test_as_installed(self):
        self.assertEqual(self.ask(), {
            "what": "settings", "problem": None, "age": 0,
            "auto_review": {"value": "off", "choices": ["merge", "finish", "off"]},
            "max_bounces": {"value": 3, "used": 3, "min": 1, "max": 10, "hermes": 3},
            "review_minutes": {"value": 3.0, "chosen": 0, "max": 30},
            "reviewer": {"name": "other / reader-2", "same_model": False, "source": "fallback", "notes": [],
                         "provider": "other", "model": "reader-2", "pick": {"chosen": False, "model": True, "provider": True}},
            "notify": {"on": False, "destination": "not set", "valid": False, "last": None},
            "can_save": True})

    def test_yamls_bare_on_and_off(self):
        self.use(Ctx({"auto_review": False, "notify": True}))
        got = self.ask()
        self.assertEqual((got["auto_review"]["value"], got["notify"]["on"]), ("off", True))
        self.use(Ctx({"auto_review": "nonsense", "notify": False, "max_bounces": "x"}))
        got = self.ask()
        self.assertEqual((got["auto_review"]["value"], got["notify"]["on"], got["max_bounces"]["value"]), ("off", False, 3))
        for saved in ("merge", "finish"):  # who turned it on keeps it
            self.use(Ctx({"auto_review": saved}))
            self.assertEqual(self.ask()["auto_review"]["value"], saved)

    def test_hermes_own_bound(self):
        self.use(Ctx({"max_bounces": 7}))
        self.config["agent"] = {"max_verify_nudges": 5}
        self.assertEqual(self.ask()["max_bounces"], {"value": 7, "used": 5, "min": 1, "max": 10, "hermes": 5})
        self.config["agent"] = {"max_verify_nudges": 40}
        self.assertEqual(self.ask()["max_bounces"], {"value": 7, "used": 7, "min": 1, "max": 10, "hermes": None})

    def reviewer(self):
        got = self.ask()["reviewer"]
        return got["name"], got["same_model"], got["source"]

    def test_who_would_review(self):
        self.config = {"model": CONFIG["model"]}
        self.assertEqual(self.reviewer(), ("the host's default model", True, "default"))
        review._TASK_REGISTERED, review._TASK_DEFAULTS = True, {"provider": "other", "model": "reader-2"}
        self.assertEqual(self.reviewer(), ("other / reader-2", False, "task"))
        self.config["auxiliary"] = {review.TASK: {"provider": "auto", "model": "writer-1-20260101"}}
        self.assertEqual(self.reviewer(), ("acme / writer-1-20260101", True, "task"))
        self.use(Ctx({"reviewer_model": "big\x1b[2K-3", "reviewer_provider": "third"}))
        self.assertEqual(self.reviewer(), ("third / big[2K-3", False, "setting"))
        self.config = {}
        self.assertIsNone(self.reviewer()[1])  # what writes is not known: not claimed

    def test_a_reviewer_hermes_did_not_grant_and_none_at_all(self):
        self.ctx.has_capability = lambda _name: False
        got = self.ask()["reviewer"]
        self.assertEqual((got["name"], got["same_model"]), ("the host's default model", True))
        self.assertIn("was not granted", got["notes"][0])
        del self.ctx.llm
        got = self.ask()["reviewer"]
        self.assertEqual((got["name"], got["same_model"]), (None, None))
        self.assertIn("does not give plugins model access", got["notes"][0])

    def test_notices_say_what_the_command_says(self):
        self.use(Ctx({"notify": "on", "notify_to": "telegram:42"}))
        notify._append_log({"key": "k", "kind": "ready", "id": "acme/widgets#pr:7", "at": 1000, "sent": False,
                            "where": "telegram:42", "why_not": "no\nroute"})
        notify._append_log({"key": "test", "kind": "test", "id": "", "at": 2000, "sent": True})
        got = self.ask()["notify"]
        self.assertGreater(got["last"].pop("age"), 1000)
        self.assertEqual(got, {"on": True, "destination": "telegram:42 (chat 42)", "valid": True, "last": {
            "kind": "ready", "about": "acme/widgets#pr:7", "sent": False, "why_not": "no route"}})
        typed = commands.handle_slash("notify")
        self.assertIn(got["destination"], typed)
        self.assertIn("Last: ready acme/widgets#pr:7, not sent (no route)", typed)
        self.use(Ctx({"notify_to": "telegram:4\u202e2; rm"}))
        got = self.ask()["notify"]
        self.assertFalse(got["valid"])
        self.assertNotIn("\u202e", got["destination"])

    def test_it_writes_nothing_and_asks_nobody(self):
        def files():
            return {os.path.join(d, n): os.stat(os.path.join(d, n)).st_mtime_ns
                    for d, _dirs, names in os.walk(grants.store_dir()) for n in names}
        before, calls = files(), len(self.gh.calls)
        self.ask()
        self.assertEqual((files(), len(self.gh.calls), self.ctx.saved, self.ctx.dispatched), (before, calls, [], []))

    def test_an_older_hermes_and_a_failure(self):
        with mock.patch.object(Ctx, "set_config", None):
            self.assertFalse(self.ask()["can_save"])
        with mock.patch.object(pipeline, "level", side_effect=RuntimeError("boom")), self.assertLogs("foreman", "WARNING"):
            self.assertIn("boom", self.ask()["problem"])


class Changing(SettingsCase):
    def test_each_setting_is_saved_and_read_back_at_once(self):
        record = self.set("auto_review", "finish")
        self.assertEqual((record["command"], record["state"], record["delivered"]), ("Setting: auto_review finish", "done", True))
        self.assertTrue(record["text"].startswith("Foreman: automatic review is now `finish`"))
        self.assertEqual(self.ask()["auto_review"]["value"], "finish")
        self.assertEqual(self.set("max_bounces", 2)["text"], "Foreman: a change now goes back to the agent at most 2 times.")
        self.assertIn("Hermes stops at 3", self.set("max_bounces", 8)["text"])
        self.assertEqual({k: self.ask()["max_bounces"][k] for k in ("value", "used")}, {"value": 8, "used": 3})
        self.set("auto_review", "off")
        self.assertEqual(self.ctx.saved, [("auto_review", "finish"), ("max_bounces", 2), ("max_bounces", 8), ("auto_review", "off")])
        self.assertEqual(self.set("review_minutes", 10)["text"], "Foreman: a review now has 10 minutes in all.")
        self.assertEqual((self.ask()["review_minutes"]["value"], self.ctx.saved[-1]), (10, ("review_minutes", 10)))
        self.config["auxiliary"] = {"foreman_review": {"timeout": 420}}
        self.assertEqual(self.ask()["review_minutes"], {"value": 10, "chosen": 10, "max": 30})
        self.assertIn("Hermes's own limit counts again for the reviewer: 7 minutes", self.set("review_minutes", 0)["text"])
        self.assertEqual(self.ask()["review_minutes"], {"value": 7, "chosen": 0, "max": 30})

    def test_only_these_keys(self):
        for key in ("notify_to", "reviewer_model", "reviewer_provider", "auto_review.x", "", None, 3, ["notify"], "__class__"):
            with self.subTest(key=key):
                self.assertIn("cannot be changed from here", self.refused("set", key=key, value="off"))
        self.assertEqual((self.ctx.saved, running.records()), ([], []))

    def test_only_these_values(self):
        for key, bad in (("auto_review", ("Merge", "on", "", None, False, ["off"], "off\n")),
                         ("max_bounces", (0, 11, -1, True, "3", 3.0, None, [3])),
                         ("review_minutes", (31, -1, True, "10", 10.0, None, [10])),
                         ("notify", (True, False, "ON", "on telegram:1", "off ", None, ["on"]))):
            for value in bad:
                with self.subTest(key=key, value=value):
                    self.assertIn("not a value `%s` takes" % key, self.refused("set", key=key, value=value))
        self.assertEqual((self.ctx.saved, running.records()), ([], []))

    def pick(self, provider, model):
        return self.click("reviewer", provider=provider, model=model)[1]

    def test_the_reviewer_is_picked_and_given_back(self):
        review._TASK_REGISTERED, review._TASK_DEFAULTS = True, {"provider": "other", "model": "reader-2"}
        record = self.pick("third", "big-3")
        self.assertEqual((record["command"], record["text"]),
                         ("Setting: reviewer third / big-3", "Foreman: third / big-3 reviews from now on."))
        self.assertEqual(self.ctx.saved, [("reviewer_model", ""), ("reviewer_provider", "third"), ("reviewer_model", "big-3")])
        choice = review.choose_model(self.ctx, self.config)  # what the next review asks for
        self.assertEqual((choice.provider, choice.model, choice.source), ("third", "big-3", "setting"))
        who = self.ask()["reviewer"]
        self.assertEqual((who["name"], who["provider"], who["model"], who["pick"]["chosen"]), ("third / big-3", "third", "big-3", True))
        self.assertIn("the same model that writes the code", self.pick("acme", "writer-1")["text"])
        self.assertEqual(self.ask()["reviewer"]["provider"], "acme")
        self.ctx.saved.clear()
        self.assertEqual(self.pick("", "")["text"], "Foreman: Hermes's own pick reviews again: other / reader-2.")
        self.assertEqual(self.ctx.saved, [("reviewer_model", ""), ("reviewer_provider", "")])
        self.assertEqual((self.ask()["reviewer"]["source"], self.ask()["reviewer"]["pick"]["chosen"]), ("task", False))

    def test_a_reviewer_that_could_not_count_is_not_saved(self):
        granted = set()
        self.ctx.has_capability = lambda name: name in granted
        self.assertIn("`llm.model_override` and `llm.provider_override`", self.refused("reviewer", provider="third", model="big-3"))
        granted.add("llm.model_override")
        self.assertIn("was not granted `llm.provider_override` (run", self.refused("reviewer", provider="third", model="big-3"))
        self.assertEqual((self.ctx.saved, running.records()), ([], []))
        self.pick("acme", "writer-2")  # of the active provider: it needs no other grant
        self.assertEqual(self.ctx.saved[-1], ("reviewer_model", "writer-2"))
        granted.clear()
        self.assertEqual(self.ask()["reviewer"]["pick"], {"chosen": True, "model": False, "provider": False})
        self.pick("", "")  # to give it back needs none
        self.assertEqual(self.ctx.settings["reviewer_model"], "")

    def test_a_reviewer_hermes_does_not_list_is_not_saved(self):
        llm = {}
        self.config["plugins"] = {"entries": {"foreman": {"llm": llm}}}
        for lists in ({"allowed_models": ["other-1"]}, {"allowed_providers": ["other"]}, {"allowed_models": []}):
            llm.clear()
            llm.update(lists)
            self.assertIn("does not list it", self.refused("reviewer", provider="third", model="big-3"))
        self.assertEqual(self.ctx.saved, [])
        llm.clear()
        llm.update(allowed_models=[" BIG-3 "], allowed_providers=["*"])
        self.pick("third", "big-3")
        self.assertEqual(self.ctx.settings["reviewer_model"], "big-3")

    def test_only_a_provider_and_a_model(self):
        for provider, model in (("third", ""), ("", "big-3"), (None, None), ("third", None), ("third", 3), ("third", ["big-3"]),
                                ("third", "big\n3"), ("third", " big-3"), ("third", "big\x1b[2K"), ("third", "b\u202eig"), ("third", "x" * 201)):
            with self.subTest(provider=provider, model=model):
                self.assertIn("not a model Hermes lists", self.refused("reviewer", provider=provider, model=model))
        self.assertEqual((self.ctx.saved, running.records()), ([], []))

    def test_a_reviewer_saved_by_halves_is_hermes_pick(self):
        self.pick("third", "big-3")
        save = Ctx.set_config

        def fails(ctx, key, value):
            if key == "reviewer_provider":
                raise OSError("disk full")
            save(ctx, key, value)
        with mock.patch.object(Ctx, "set_config", fails), self.assertLogs("foreman", "WARNING"):
            self.assertIn("disk full. Until you choose again, Hermes's own pick reviews.", self.pick("fourth", "small-1")["text"])
        self.assertEqual(self.ctx.settings["reviewer_model"], "")
        with mock.patch.object(Ctx, "set_config", None):
            self.assertEqual(self.pick("third", "big-3")["text"], "Foreman: cannot save it: this Hermes cannot save plugin settings from a command")

    def test_notices_on_need_a_destination(self):
        for settings in ({}, {"notify_to": "nowhere at all"}, {"notify_to": "desktop"}):
            self.use(Ctx(settings))
            self.assertIn("say where to send them: `/foreman notify on telegram`", self.refused("set", key="notify", value="on"))
            self.assertEqual(self.ctx.saved, [])
        self.use(Ctx({"notify_to": "telegram:42"}))
        self.assertIn("notifications are on, to telegram:42", self.set("notify", "on")["text"])
        self.assertEqual(self.set("notify", "off")["text"], "Foreman: notifications are off.")
        self.assertEqual(self.ctx.saved, [("notify", "on"), ("notify", "off")])  # the destination is never written

    def test_what_cannot_be_saved_says_so(self):
        self.ctx.settings["notify_to"] = "telegram"
        with mock.patch.object(Ctx, "set_config", None):
            for key, value in (("auto_review", "off"), ("max_bounces", 2), ("notify", "on"), ("notify", "off")):
                self.assertIn("cannot save it: this Hermes cannot save", self.set(key, value)["text"])
        with mock.patch.object(Ctx, "set_config", side_effect=PermissionError("managed\ninstall")), \
                self.assertLogs("foreman", "WARNING"):
            self.assertEqual(self.set("auto_review", "off")["text"],
                             "Foreman: cannot save it: PermissionError: managed install")

    def test_a_change_is_never_news_nor_the_last_result(self):
        self.click("verdict", number=7, repo="acme/widgets")
        for value in range(1, 11):
            self.set("max_bounces", value)
        shown = panel_api.read_commands(running._dir())
        self.assertIn("/foreman verdict 7", [c["command"].split(" --repo")[0] for c in shown if not c["read"]])
        self.assertEqual([c for c in shown if c["command"].startswith("Setting") and not c["read"]], [])
        self.assertIn("/foreman verdict 7", running.cmd_result("", (test_act.SID,)).splitlines()[0])

    def test_a_setting_leaves_the_open_question_alone(self):
        running.keep_choice(running.Choice("which?", "merge 7", [self.root]), [test_act.KEYS[0], SID])
        self.set("auto_review", "off")
        self.assertIsNotNone(running.open_choice((SID,)))

    def test_a_test_notice(self):
        self.assertIn("no destination yet", self.click("notify_test")[1]["text"])
        self.assertEqual(self.ctx.dispatched, [])
        self.use(Ctx({"notify_to": "telegram"}))
        record = self.click("notify_test", text="x; rm", to="discord:#evil")[1]
        self.assertEqual(record["command"], "/foreman notify test")
        self.assertTrue(record["text"].startswith("Foreman: sent this to telegram:"))
        [(_tool, args)] = self.ctx.dispatched
        self.assertIn('hermes send --to "telegram" --file ', args["command"])
        self.assertIn("(Test message", self.ctx.sent_texts[0])

    def test_the_agent_has_no_way_to_it(self):
        """Its tools take no setting, what registers them gives ``act`` to the interface only, and its shell is stopped."""
        got = {"tools": [], "rpc": {}, "commands": []}
        ctx = types.SimpleNamespace(
            register_hook=lambda *a, **k: None, register_command=lambda name, *a, **k: got["commands"].append(name),
            register_rpc=got["rpc"].__setitem__, register_tool=lambda **k: got["tools"].append(k))
        import importlib.util
        root = os.path.dirname(os.path.dirname(os.path.abspath(act.__file__)))
        spec = importlib.util.spec_from_file_location("foreman_plugin", os.path.join(root, "__init__.py"),
                                                      submodule_search_locations=[root])
        import sys
        plugin = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"foreman_plugin": plugin}):
            spec.loader.exec_module(plugin)
            plugin.register(ctx)
        self.assertEqual({t["name"]: sorted(t["schema"]["parameters"]["properties"]) for t in got["tools"]},
                         {"foreman_check": ["path"], "foreman_review": ["path"]})
        self.assertEqual((sorted(got["rpc"]), got["commands"]), (["act", "read", "where"], ["foreman"]))
        with open(os.path.join(root, "dashboard", "plugin_api.py"), encoding="utf-8") as fh:
            self.assertNotRegex(fh.read(), r"\bact\b|set_config")  # the REST route
        for key in (*act.SETTINGS, "reviewer_model", "reviewer_provider"):
            command = "hermes config set plugins.entries.foreman.settings.%s off" % key
            blocked = gate.on_pre_tool_call(tool_name="terminal", args={"command": command, "workdir": self.root})
            self.assertEqual(blocked["action"], "block", command)


if __name__ == "__main__":
    unittest.main()
