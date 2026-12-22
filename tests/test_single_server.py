"""Tests for running against one server instead of two.

Either Emby or Dispatcharr on its own is a complete setup. These check that
the slot list, the config check, the state builder and each push path all
follow whichever servers are actually configured, and that neither server
being absent or unreachable breaks the other.

No server is involved: the Emby channel fetch and the Dispatcharr transport
are both stubbed.
"""

import argparse
import contextlib
import io
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (os.path.dirname(HERE), HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import emby_logo_vault as elv  # noqa: E402
from test_dispatcharr import DisCase, channel, logo  # noqa: E402
from test_vault import PNG, VaultCase  # noqa: E402

DIS = elv.DISPATCHARR

ENV_KEYS = ["EMBY_URL", "EMBY_API_KEY", "DISPATCHARR_URL",
            "DISPATCHARR_API_KEY", "DISPATCHARR_USER", "DISPATCHARR_PASS"]


def cli_args(**kw):
    """An argparse namespace shaped like the one configure() receives."""
    ns = argparse.Namespace(url=None, key=None, vault="./vault",
                            dispatcharr_url=None, dispatcharr_key=None,
                            dispatcharr_user=None, dispatcharr_pass=None)
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


class TestEnabledFlags(VaultCase):
    def test_emby_needs_both_a_url_and_a_key(self):
        elv.STATE["base"] = elv.STATE["key"] = None
        self.assertFalse(elv.emby_enabled())

        elv.STATE["base"] = "http://emby.invalid:8096"
        self.assertFalse(elv.emby_enabled())

        elv.STATE["key"] = "k"
        self.assertTrue(elv.emby_enabled())

        elv.STATE["base"] = ""
        self.assertFalse(elv.emby_enabled())

    def test_slots_follow_whichever_servers_are_configured(self):
        elv.STATE["dis_base"], elv.STATE["dis_key"] = "http://d.invalid", "k"
        self.assertEqual(elv.active_slots(), elv.IMAGE_TYPES + [DIS])

        elv.STATE["dis_base"] = ""
        self.assertEqual(elv.active_slots(), elv.IMAGE_TYPES)

        elv.STATE["dis_base"], elv.STATE["dis_key"] = "http://d.invalid", "k"
        elv.STATE["base"] = ""
        self.assertEqual(elv.active_slots(), [DIS])

    def test_neither_server_leaves_no_slots(self):
        elv.STATE["base"] = elv.STATE["dis_base"] = ""
        self.assertEqual(elv.active_slots(), [])


class TestConfigure(VaultCase):
    """configure() reads the environment, so each test starts from a clean one."""

    def setUp(self):
        super().setUp()
        self._env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_dispatcharr_alone_is_a_complete_setup(self):
        elv.configure(cli_args(vault=self.dir,
                               dispatcharr_url="http://d.invalid:9191",
                               dispatcharr_key="k"))
        self.assertTrue(elv.dis_enabled())
        self.assertFalse(elv.emby_enabled())

    def test_emby_alone_is_a_complete_setup(self):
        elv.configure(cli_args(vault=self.dir, url="http://e.invalid:8096",
                               key="k"))
        self.assertTrue(elv.emby_enabled())
        self.assertFalse(elv.dis_enabled())

    def test_both_together_are_fine(self):
        elv.configure(cli_args(vault=self.dir, url="http://e.invalid:8096",
                               key="k", dispatcharr_url="http://d.invalid:9191",
                               dispatcharr_key="dk"))
        self.assertTrue(elv.emby_enabled())
        self.assertTrue(elv.dis_enabled())

    def test_no_server_at_all_is_refused(self):
        with self.assertRaises(SystemExit) as cm:
            elv.configure(cli_args(vault=self.dir))
        self.assertIn("No server configured", str(cm.exception))

    def test_an_emby_url_without_a_key_is_refused(self):
        with self.assertRaises(SystemExit) as cm:
            elv.configure(cli_args(vault=self.dir, url="http://e.invalid:8096"))
        self.assertIn("EMBY_API_KEY", str(cm.exception))

    def test_an_emby_key_without_a_url_is_refused(self):
        with self.assertRaises(SystemExit) as cm:
            elv.configure(cli_args(vault=self.dir, key="k"))
        self.assertIn("EMBY_URL", str(cm.exception))

    def test_a_dispatcharr_url_without_credentials_is_still_refused(self):
        with self.assertRaises(SystemExit) as cm:
            elv.configure(cli_args(vault=self.dir,
                                   dispatcharr_url="http://d.invalid:9191"))
        self.assertIn("DISPATCHARR_API_KEY", str(cm.exception))

    def test_an_unwritable_vault_is_reported_clearly(self):
        """The usual Docker snag: a bind mount owned by another user."""
        locked = os.path.join(self.dir, "locked")
        os.makedirs(locked)
        os.chmod(locked, 0o555)
        if os.access(locked, os.W_OK):
            os.chmod(locked, 0o755)
            self.skipTest("running as root, which ignores the mode")
        self.addCleanup(lambda: os.path.isdir(locked) and os.chmod(locked, 0o755))

        with self.assertRaises(SystemExit) as cm:
            elv.configure(cli_args(vault=locked, url="http://e.invalid:8096",
                                   key="k"))
        self.assertIn("not writable", str(cm.exception))
        self.assertIn("PUID", str(cm.exception))

    def test_a_vault_path_that_cannot_be_created_is_reported_clearly(self):
        blocker = os.path.join(self.dir, "a-file")
        with open(blocker, "w") as fh:
            fh.write("not a directory")

        with self.assertRaises(SystemExit) as cm:
            elv.configure(cli_args(vault=os.path.join(blocker, "vault"),
                                   url="http://e.invalid:8096", key="k"))
        self.assertIn("Cannot create the vault", str(cm.exception))

    def test_the_environment_is_read_when_no_flags_are_given(self):
        os.environ["DISPATCHARR_URL"] = "http://d.invalid:9191"
        os.environ["DISPATCHARR_API_KEY"] = "k"
        elv.configure(cli_args(vault=self.dir))
        self.assertTrue(elv.dis_enabled())
        self.assertFalse(elv.emby_enabled())


class TestEmbyCallsAreSkipped(VaultCase):
    def test_the_channel_fetch_returns_nothing_without_emby(self):
        def boom(*a, **k):
            raise AssertionError("Emby must not be called when it is off")
        self.stub("api_json", boom)

        elv.STATE["base"] = ""
        self.assertEqual(elv.fetch_channels(), [])


class TestStateWithoutEmby(DisCase):
    """Dispatcharr configured, Emby not."""

    def setUp(self):
        super().setUp()
        elv.STATE["base"] = elv.STATE["key"] = ""

        def boom(*a, **k):
            raise AssertionError("Emby must not be called when it is off")
        self.stub("api_json", boom)

    def test_only_the_dispatcharr_slot_is_reported(self):
        self.serve()
        st = elv.build_state()
        self.assertEqual(st["types"], [DIS])
        self.assertFalse(st["emby"])
        self.assertTrue(st["dispatcharr"])

    def test_dispatcharr_channels_still_get_rows(self):
        self.serve(channels=[channel(1, "CBC", logo_id=10),
                             channel(2, "TSN", logo_id=11)],
                   logos=[logo(10, "/data/cbc.png"), logo(11, "/data/tsn.png")])
        st = elv.build_state()
        self.assertEqual(sorted(c["key"] for c in st["channels"]),
                         ["cbc", "tsn"])
        self.assertTrue(all(not c["in_emby"] for c in st["channels"]))

    def test_drift_is_still_detected(self):
        self.serve(channels=[channel(1, "CBC", logo_id=11)],
                   logos=[logo(11, "http://provider.example/new.png")])
        elv.write_manifest({"channels": {"cbc": {"name": "CBC", "images": {
            DIS: dict(elv.vault_write_image("CBC", DIS, PNG, "image/png"),
                      tag="/data/cbc.png")}}}})
        slot = next(c for c in elv.build_state()["channels"]
                    if c["key"] == "cbc")["slots"][DIS]
        self.assertEqual(slot["status"], "differs")

    def test_backup_saves_the_dispatcharr_logo(self):
        self.serve(channels=[channel(1, "CBC", logo_id=10)],
                   logos=[logo(10, "/data/cbc.png")],
                   images={"10": PNG})
        r = elv.do_backup()
        self.assertEqual(r["saved"], 1)
        self.assertEqual(r["failed"], 0)
        rec = elv.read_manifest()["channels"]["cbc"]["images"][DIS]
        self.assertEqual(rec["tag"], "/data/cbc.png")

    def test_a_push_to_dispatcharr_still_works(self):
        self.serve(channels=[channel(1, "CBC", logo_id=None)],
                   logos=[], images={})
        elv.write_manifest({"channels": {"cbc": {"name": "CBC", "images": {
            DIS: elv.vault_write_image("CBC", DIS, PNG, "image/png")}}}})
        results = elv.do_push_dispatcharr(["cbc"])
        self.assertTrue(results[0]["ok"], results[0]["msg"])
        self.assertEqual(self.patches(), [{"override": {"logo_id": 99}}])

    def test_a_channel_with_no_logo_at_all_is_pushed_not_skipped(self):
        """Neither side carries a URL, which is not a match."""
        self.serve(channels=[channel(1, "CBC", logo_id=None)], logos=[])
        elv.write_manifest({"channels": {"cbc": {"name": "CBC", "images": {
            DIS: dict(elv.vault_write_image("CBC", DIS, PNG, "image/png"),
                      tag=None)}}}})
        results = elv.do_push_dispatcharr(["cbc"], force=False)
        self.assertNotIn("skipped", results[0]["msg"])
        self.assertEqual(len(self.patches()), 1)

    def test_pushing_to_emby_is_refused_rather_than_attempted(self):
        with self.assertRaises(RuntimeError) as cm:
            elv.do_restore([("cbc", "Primary")])
        self.assertIn("Emby is not configured", str(cm.exception))

    def test_copying_between_slots_falls_back_to_the_one_slot_there_is(self):
        self.serve(channels=[channel(1, "CBC", logo_id=10)],
                   logos=[logo(10, "/data/cbc.png")], images={"10": PNG})
        # Primary is not an active slot here, so nothing should be written and
        # nothing should raise.
        r = elv.do_copy_slot(["cbc"], source="Primary")
        self.assertEqual(r["copied"], 0)


class TestStateWithoutDispatcharr(VaultCase):
    """The original single-server setup, unchanged."""

    def setUp(self):
        super().setUp()
        elv.STATE["dis_base"] = elv.STATE["dis_key"] = ""
        self.stub("fetch_channels", lambda: [
            {"Id": "e1", "Name": "CBC", "ChannelNumber": "1",
             "ImageTags": {"Primary": "t1"}},
        ])
        self.stub("fetch_image", lambda i, t: (PNG, "image/png"))

    def test_only_the_emby_slots_are_reported(self):
        st = elv.build_state()
        self.assertEqual(st["types"], elv.IMAGE_TYPES)
        self.assertTrue(st["emby"])
        self.assertFalse(st["dispatcharr"])

    def test_pushing_to_dispatcharr_is_refused(self):
        with self.assertRaises(RuntimeError) as cm:
            elv.do_push_dispatcharr(["cbc"])
        self.assertIn("Dispatcharr is not configured", str(cm.exception))


class TestEmbyUnreachable(DisCase):
    """Emby configured but down. The Dispatcharr side must survive it, the
    same way the Emby side survives Dispatcharr being down."""

    def test_the_dispatcharr_side_still_renders(self):
        def boom(*a, **k):
            raise RuntimeError("Cannot reach Emby at http://e.invalid: timed out")
        self.stub("fetch_channels", boom)
        self.serve(channels=[channel(1, "CBC", logo_id=10)],
                   logos=[logo(10, "/data/cbc.png")])

        st = elv.build_state()
        self.assertIn("Cannot reach Emby", st["emby_error"])
        self.assertIsNone(st["dispatcharr_error"])
        self.assertEqual([c["key"] for c in st["channels"]], ["cbc"])
        self.assertEqual(st["types"], elv.IMAGE_TYPES + [DIS])

    def test_status_reports_it(self):
        def boom(*a, **k):
            raise RuntimeError("Cannot reach Emby at http://e.invalid: timed out")
        self.stub("fetch_channels", boom)
        self.serve()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            elv.cmd_status(argparse.Namespace())
        self.assertIn("Emby unreachable", out.getvalue())


class TestRestoreTargetDefault(DisCase):
    """restore picks its destination from what is configured."""

    def setUp(self):
        super().setUp()
        self.pushed = []
        self.stub("do_restore", lambda t, force=False: self._note("emby", t))
        self.stub("do_push_dispatcharr",
                  lambda k, force=False: self._note("dispatcharr", k))
        self.stub("build_state", lambda *a, **k: {"channels": [{
            "key": "cbc", "name": "CBC", "excluded": False,
            "slots": {t: {"vault": {"file": "x"}, "status": "differs"}
                      for t in elv.VAULT_SLOTS},
        }]})

    def _note(self, where, items):
        self.pushed.append(where)
        return [{"key": "cbc", "type": "x", "ok": True, "msg": ""}]

    def run_restore(self, target=None):
        self.pushed = []
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            elv.cmd_restore(argparse.Namespace(
                target=target, preview=False, force=True))
        return out.getvalue()

    def test_with_both_configured_the_default_is_still_emby(self):
        self.run_restore()
        self.assertEqual(self.pushed, ["emby"])

    def test_with_only_dispatcharr_the_default_is_dispatcharr(self):
        elv.STATE["base"] = elv.STATE["key"] = ""
        self.run_restore()
        self.assertEqual(self.pushed, ["dispatcharr"])

    def test_both_can_still_be_asked_for_explicitly(self):
        self.run_restore("both")
        self.assertEqual(self.pushed, ["emby", "dispatcharr"])

    def test_asking_for_emby_without_emby_is_refused(self):
        elv.STATE["base"] = elv.STATE["key"] = ""
        with self.assertRaises(SystemExit) as cm:
            self.run_restore("emby")
        self.assertIn("Emby is not configured", str(cm.exception))

    def test_asking_for_dispatcharr_without_dispatcharr_is_refused(self):
        elv.STATE["dis_base"] = ""
        with self.assertRaises(SystemExit) as cm:
            self.run_restore("dispatcharr")
        self.assertIn("Dispatcharr is not configured", str(cm.exception))


class TestFillNeedsTwoSlots(DisCase):
    def test_fill_is_refused_when_only_one_slot_is_configured(self):
        elv.STATE["base"] = elv.STATE["key"] = ""
        self.stub("build_state", lambda *a, **k: {"types": [DIS], "channels": []})
        with self.assertRaises(SystemExit) as cm:
            elv.cmd_fill(argparse.Namespace(source="Primary", overwrite=False))
        self.assertIn("nothing to fill", str(cm.exception))

    def test_fill_falls_back_to_a_configured_source(self):
        """--source Primary with Emby off would otherwise copy from nothing."""
        self.serve()
        self.stub("fetch_channels", list)
        seen = {}
        self.stub("do_copy_slot", lambda keys, source="Primary", targets=None,
                  overwrite=False: seen.update(source=source) or
                  {"copied": 0, "skipped": 0, "no_source": 0})
        self.stub("build_state", lambda *a, **k: {
            "types": [DIS, "Primary"], "channels": []})
        with contextlib.redirect_stdout(io.StringIO()):
            elv.cmd_fill(argparse.Namespace(source="LogoLight", overwrite=False))
        self.assertEqual(seen["source"], DIS)


class TestPageMentionsBothServers(unittest.TestCase):
    """The page is served as one string, so a stale control would be invisible
    to every other test here."""

    def test_each_push_button_is_hidden_until_its_server_is_configured(self):
        self.assertIn('id="push" disabled hidden', elv.PAGE)
        self.assertIn('id="pushdis" disabled hidden', elv.PAGE)
        self.assertIn('document.getElementById("push").hidden=!DATA.emby',
                      elv.PAGE)
        self.assertIn('document.getElementById("pushdis").hidden=!DATA.dispatcharr',
                      elv.PAGE)

    def test_the_grid_no_longer_claims_to_be_loading_from_emby(self):
        self.assertNotIn("Loading channels from Emby", elv.PAGE)


if __name__ == "__main__":
    unittest.main()
