"""Tests for channel groups coming from Dispatcharr as well as Emby.

Groups are how you keep whole categories out of bulk operations: events, PPV,
adult, 24/7 filler. Emby carries them as tags from the M3U's tvg-group, and
Dispatcharr has its own channel groups. Both usually derive from the same M3U,
so matching by name means one rule covers a channel wherever it appears.

No server is involved: the Dispatcharr transport is stubbed and the Emby
channel fetch is replaced.
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (os.path.dirname(HERE), HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import emby_logo_vault as elv  # noqa: E402
from test_dispatcharr import DisCase, channel, group, logo  # noqa: E402
from test_vault import PNG, VaultCase  # noqa: E402

DIS = elv.DISPATCHARR


def emby_channel(cid, name, number="1", tags=(), tagged_images=("Primary",)):
    return {"Id": cid, "Name": name, "ChannelNumber": number,
            "Tags": list(tags),
            "ImageTags": {t: "tag-" + t for t in tagged_images}}


class TestGroupResolution(unittest.TestCase):
    def test_the_override_group_wins_over_the_providers(self):
        ch = channel(1, "CBC", group_id=5, effective_group_id=9)
        self.assertEqual(elv.dis_group_id(ch), 9)

    def test_falls_back_to_the_channels_own_group(self):
        self.assertEqual(elv.dis_group_id(channel(1, "CBC", group_id=5)), 5)

    def test_no_group_at_all(self):
        self.assertIsNone(elv.dis_group_id(channel(1, "CBC")))

    def test_group_zero_is_a_real_group_not_a_missing_one(self):
        """0 is falsy, so a naive "or" would fall through past it."""
        self.assertEqual(elv.dis_group_id(channel(1, "CBC", group_id=0)), 0)
        # The case that actually separates "is not None" from "or": an
        # override of 0 must win over the provider's group, not be skipped.
        self.assertEqual(
            elv.dis_group_id(channel(1, "CBC", group_id=5,
                                     effective_group_id=0)), 0)


class TestMergingGroups(unittest.TestCase):
    def test_emby_tags_and_the_dispatcharr_group_combine(self):
        e = emby_channel("e1", "CBC", tags=["News"])
        d = dict(channel(1, "CBC"), _group="Canada")
        self.assertEqual(elv.all_groups(e, d), ["News", "Canada"])

    def test_the_same_name_from_both_appears_once(self):
        e = emby_channel("e1", "CBC", tags=["Events"])
        d = dict(channel(1, "CBC"), _group="Events")
        self.assertEqual(elv.all_groups(e, d), ["Events"])

    def test_either_side_alone(self):
        e = emby_channel("e1", "CBC", tags=["News"])
        d = dict(channel(1, "CBC"), _group="Canada")
        self.assertEqual(elv.all_groups(e, None), ["News"])
        self.assertEqual(elv.all_groups(None, d), ["Canada"])
        self.assertEqual(elv.all_groups(None, None), [])

    def test_a_dispatcharr_channel_with_no_group_adds_nothing(self):
        d = dict(channel(1, "CBC"), _group="")
        self.assertEqual(elv.all_groups(None, d), [])


class TestExclusionRule(unittest.TestCase):
    def test_a_group_rule_excludes(self):
        rules = {"groups": ["Events"], "patterns": []}
        self.assertTrue(elv.excluded_by("PPV Boxing", ["Events"], rules))
        self.assertFalse(elv.excluded_by("CBC", ["News"], rules))

    def test_a_name_pattern_still_excludes(self):
        rules = {"groups": [], "patterns": ["ppv"]}
        self.assertTrue(elv.excluded_by("PPV Boxing", [], rules))

    def test_no_name_does_not_crash(self):
        self.assertFalse(elv.excluded_by(None, [], {"groups": [], "patterns": ["x"]}))


class TestGroupsReachTheState(DisCase):
    """A Dispatcharr group has to show up in the panel and in the counts."""

    def setUp(self):
        super().setUp()
        self.stub("fetch_channels", list)      # Dispatcharr only
        elv.STATE["base"] = elv.STATE["key"] = ""

    def serve_guide(self):
        self.serve(
            channels=[channel(1, "CBC News", logo_id=10, group_id=1),
                      channel(2, "PPV Boxing", logo_id=11, group_id=2),
                      channel(3, "PPV Wrestling", logo_id=11, group_id=2)],
            logos=[logo(10, "/d/cbc.png"), logo(11, "/d/ppv.png")],
            groups=[group(1, "News"), group(2, "Events")])

    def test_the_groups_panel_lists_dispatcharr_groups(self):
        self.serve_guide()
        st = elv.build_state()
        self.assertEqual({g["name"]: g["count"] for g in st["groups"]},
                         {"Events": 2, "News": 1})

    def test_each_row_carries_its_group(self):
        self.serve_guide()
        rows = {c["name"]: c["groups"] for c in elv.build_state()["channels"]}
        self.assertEqual(rows["CBC News"], ["News"])
        self.assertEqual(rows["PPV Boxing"], ["Events"])

    def test_excluding_a_group_marks_those_rows(self):
        self.serve_guide()
        elv.write_rules({"groups": ["Events"], "patterns": []})
        st = elv.build_state()
        excluded = {c["name"] for c in st["channels"] if c["excluded"]}
        self.assertEqual(excluded, {"PPV Boxing", "PPV Wrestling"})
        self.assertEqual(st["excluded_count"], 2)

    def test_an_ungrouped_channel_is_counted_as_ungrouped(self):
        self.serve(channels=[channel(1, "Loose", logo_id=10)],
                   logos=[logo(10, "/d/x.png")], groups=[])
        st = elv.build_state()
        self.assertEqual([g["name"] for g in st["groups"]], ["Ungrouped"])

    def test_an_override_group_is_what_counts(self):
        self.serve(channels=[channel(1, "CBC", group_id=1,
                                     effective_group_id=2)],
                   logos=[], groups=[group(1, "News"), group(2, "Events")])
        row = elv.build_state()["channels"][0]
        self.assertEqual(row["groups"], ["Events"])

    def test_a_dispatcharr_without_the_groups_endpoint_still_works(self):
        """groups=None leaves it 404ing, as an older build would."""
        self.serve(channels=[channel(1, "CBC", logo_id=10, group_id=1)],
                   logos=[logo(10, "/d/cbc.png")])
        st = elv.build_state()
        self.assertIsNone(st["dispatcharr_error"])
        self.assertEqual([c["name"] for c in st["channels"]], ["CBC"])
        self.assertEqual([g["name"] for g in st["groups"]], ["Ungrouped"])


class TestBackupHonoursDispatcharrGroups(DisCase):
    """The point of the feature: excluding a group must actually skip it."""

    def setUp(self):
        super().setUp()
        self.stub("fetch_channels", list)
        elv.STATE["base"] = elv.STATE["key"] = ""
        self.serve(
            channels=[channel(1, "CBC News", logo_id=10, group_id=1),
                      channel(2, "PPV Boxing", logo_id=11, group_id=2)],
            logos=[logo(10, "/d/cbc.png"), logo(11, "/d/ppv.png")],
            images={"10": PNG, "11": PNG},
            groups=[group(1, "News"), group(2, "Events")])

    def test_without_a_rule_both_are_saved(self):
        r = elv.do_backup()
        self.assertEqual(r["saved"], 2)
        self.assertEqual(sorted(elv.read_manifest()["channels"]),
                         ["cbcnews", "ppvboxing"])

    def test_excluding_events_skips_it(self):
        elv.write_rules({"groups": ["Events"], "patterns": []})
        r = elv.do_backup()
        self.assertEqual(r["saved"], 1)
        self.assertEqual(list(elv.read_manifest()["channels"]), ["cbcnews"])

    def test_an_explicit_target_still_overrides_the_rule(self):
        """Exclusions govern bulk runs, not a slot you asked for by hand."""
        elv.write_rules({"groups": ["Events"], "patterns": []})
        r = elv.do_backup(targets=[("ppvboxing", DIS)])
        self.assertEqual(r["saved"], 1)
        self.assertEqual(list(elv.read_manifest()["channels"]), ["ppvboxing"])


class TestBothServers(DisCase):
    """With Emby and Dispatcharr configured, one rule should cover both."""

    def setUp(self):
        super().setUp()
        self.stub("fetch_channels", lambda: [
            emby_channel("e1", "PPV Boxing"),     # no Emby tags at all
            emby_channel("e2", "CBC News"),
        ])
        self.stub("fetch_image", lambda i, t: (PNG, "image/png"))
        self.serve(
            channels=[channel(1, "PPV Boxing", logo_id=11, group_id=2),
                      channel(2, "CBC News", logo_id=10, group_id=1)],
            logos=[logo(10, "/d/cbc.png"), logo(11, "/d/ppv.png")],
            images={"10": PNG, "11": PNG},
            groups=[group(1, "News"), group(2, "Events")])

    def test_a_dispatcharr_group_excludes_the_emby_slots_too(self):
        """Emby has no tags here, so only Dispatcharr knows it is an event."""
        elv.write_rules({"groups": ["Events"], "patterns": []})
        st = elv.build_state()
        row = next(c for c in st["channels"] if c["name"] == "PPV Boxing")
        self.assertTrue(row["excluded"])
        self.assertEqual(row["groups"], ["Events"])

        elv.do_backup()
        saved = elv.read_manifest()["channels"]
        self.assertNotIn("ppvboxing", saved)
        self.assertIn("cbcnews", saved)

    def test_without_the_rule_the_emby_slots_are_saved(self):
        elv.do_backup()
        self.assertIn("ppvboxing", elv.read_manifest()["channels"])


class TestEmbyOnlyUnchanged(VaultCase):
    """Emby's own grouping must behave exactly as it did before."""

    def setUp(self):
        super().setUp()
        elv.STATE["dis_base"] = elv.STATE["dis_key"] = ""
        self.stub("fetch_channels", lambda: [
            emby_channel("e1", "PPV Boxing", tags=["Events"]),
            emby_channel("e2", "CBC News", tags=["News"]),
        ])
        self.stub("fetch_image", lambda i, t: (PNG, "image/png"))

    def test_groups_still_come_from_emby_tags(self):
        st = elv.build_state()
        self.assertEqual({g["name"]: g["count"] for g in st["groups"]},
                         {"Events": 1, "News": 1})

    def test_excluding_still_works(self):
        elv.write_rules({"groups": ["Events"], "patterns": []})
        elv.do_backup()
        self.assertEqual(list(elv.read_manifest()["channels"]), ["cbcnews"])


if __name__ == "__main__":
    unittest.main()
