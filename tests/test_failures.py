"""Failures that used to crash a call, hang it or return a wrong success, each shown through the real code."""

import asyncio
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from cavi_mcp_core.contracts import failure
from cavi_mcp_core.proc import Result
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError

from cavi_premiere_mcp import clip_tools, host, timeline
from cavi_premiere_mcp.server import mcp

JSX = Path(host.__file__).with_name("jsx")


def reached_the_app(*args, **kwargs):
    raise AssertionError("the call reached Premiere")


NODE_FILES = """
var fs = require("fs");
function File(path) { this.fsName = path; this.name = path.split("/").pop(); this.exists = true; this.text = ""; }
File.prototype.open = function () { return true; };
File.prototype.write = function (text) { this.text += text; };
File.prototype.close = function () { fs.writeFileSync(this.fsName, this.text); };
"""

TWO_SEQUENCES = """
var ProjectItemType = {BIN: 1, ROOT: 2, CLIP: 3};
var item = {name: "a.mp4", type: 3, nodeId: "m", getMediaPath: function () { return "/m/a.mp4"; },
    getColorLabel: function () { return 0; }, isOffline: function () { return false; },
    getProjectMetadata: function () { return ""; },
    getInPoint: function () { return {seconds: 0}; }, getOutPoint: function () { return {seconds: 3}; },
    setInPoint: function () {}, setOutPoint: function () {}};
function placed(source, at) {
    return {name: source.name, start: {seconds: at}, end: {seconds: at + 3}, inPoint: {seconds: 0},
        outPoint: {seconds: 3}, projectItem: source};
}
function sequence(name, id) {
    var lane = {name: "V1", transitions: {numItems: 0}, clips: {numItems: 1, 0: placed(item, 0)},
        overwriteClip: function (source, at) { this.clips[this.clips.numItems++] = placed(source, at); }};
    return {name: name, sequenceID: id, projectItem: {nodeId: "s" + id}, timebase: "10160640000", end: "0",
        frameSizeHorizontal: 1920, frameSizeVertical: 1080, markers: {getFirstMarker: function () { return null; }},
        videoTracks: {numTracks: 1, 0: lane}, audioTracks: {numTracks: 0}};
}
var first = sequence("First", "1"), active = sequence("Active", "2");
var app = {project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 1, 0: item}},
    sequences: {numSequences: 2, 0: first, 1: active}, activeSequence: active,
    openSequence: function (id) { this.activeSequence = id === "1" ? first : active; }}};
"""


def node_relay(stub):
    """A relay that runs each job in node against a stubbed Premiere and answers as the Bridge relay does."""
    def relay(body, timeout):
        script = NODE_FILES + stub + f"\nprocess.stdout.write(String(eval({json.dumps(body)})));"
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout
    return relay


@unittest.skipUnless(shutil.which("node"), "node is required")
class ActiveSequenceTest(unittest.TestCase):
    def test_a_copy_without_a_sequence_goes_to_the_active_one(self):
        with mock.patch.object(host, "relay", node_relay(TWO_SEQUENCES)):
            copied = clip_tools.copy(None, "video", 0, 1.0, None, 5.0, None, 60)
        self.assertEqual((copied["sequence"], copied["clip"]["start"]), ("Active", 5))

    def test_new_project_checks_collisions_and_preserves_edits_before_replacing(self):
        cases = (
            ("unused", False, ["new"], "new project", None),
            ("create", True, ["save", "close", "remove", "new"], "new project", None),
            ("collision", False, [], "original", "Already exists"),
            ("save", True, ["save"], "original", "could not save"),
            ("close", True, ["save", "close"], "saved edits", "could not close"),
            ("remove", True, ["save", "close", "remove"], "saved edits", "Could not replace"),
        )
        for outcome, replace, expected_events, contents, error in cases:
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as folder:
                target, events = Path(folder) / "edit.prproj", Path(folder) / "events"
                events.touch()
                if replace:
                    target.write_text("original")
                relay = node_relay(f"""
var outcome = {json.dumps(outcome)}, projectPath = {json.dumps(str(target))};
function log(event) {{ fs.appendFileSync({json.dumps(str(events))}, event + "\\n"); }}
function File(path) {{
    this.fsName = path; this.name = path.split("/").pop(); this.exists = fs.existsSync(path); this.text = "";
}}
File.prototype.remove = function () {{
    log("remove");
    if (outcome === "remove") return false;
    fs.unlinkSync(this.fsName);
    return true;
}};
var app = {{projects: {{numProjects: outcome === "unused" ? 0 : 1, 0: {{path: projectPath,
    save: function () {{
        log("save");
        if (outcome === "save") return 1;
        fs.writeFileSync(projectPath, "saved edits");
        return 0;
    }},
    closeDocument: function () {{
        log("close");
        if (outcome !== "close") app.projects.numProjects = 0;
    }}}}}},
    newProject: function (path) {{
        log("new");
        fs.writeFileSync(path, "new project", {{flag: "wx"}});
        app.project = {{path: path, name: "edit", sequences: {{numSequences: 0}}}};
        return true;
    }}}};
""")

                def busy_premiere(body, timeout):
                    if outcome == "collision":
                        self.assertFalse(target.exists())
                        target.write_text("original")
                    if outcome != "unused":
                        self.assertEqual(target.read_text(), "original")
                    return relay(body, timeout)

                with mock.patch.object(host, "relay", busy_premiere):
                    if error:
                        with self.assertRaisesRegex(RuntimeError, error):
                            host.project("new", target, replace, False, False, 60)
                    else:
                        host.project("new", target, replace, False, False, 60)
                self.assertEqual(events.read_text().splitlines(), expected_events)
                self.assertEqual(target.read_text(), contents)

    def test_a_cut_closes_only_a_project_open_at_its_path(self):
        script = NODE_FILES + """
var closed = [];
function project(path) { return {path: path, closeDocument: function () { closed.push(path); }}; }
var app = {projects: {numProjects: 2, 0: project("/work/edit.prproj"), 1: project("/cuts/cut.prproj")},
    newProject: function () { return false; }};
""" + (JSX / "lib.jsx").read_text() + (JSX / "cut.jsx").read_text() + """
try { run({project: "/cuts/cut.prproj", clips: []}, {warnings: [], errors: []}); } catch (error) {}
process.stdout.write(JSON.stringify(closed));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["/cuts/cut.prproj"])


SHARED_NAMES = """
var ProjectItemType = {BIN: 1, ROOT: 2, CLIP: 3};
function item(name, id, path) {
    return {name: name, type: 3, nodeId: id, getMediaPath: function () { return path; },
        getColorLabel: function () { return 0; }, isOffline: function () { return false; },
        getProjectMetadata: function () { return ""; },
        getInPoint: function () { return {seconds: 0}; }, getOutPoint: function () { return {seconds: 3}; },
        setInPoint: function () {}, setOutPoint: function () {}};
}
var a = item("a.mp4", "i1", "/m/a.mp4"), b = item("b.mp4", "i2", "/m/b.mp4"), copy = item("b take", "i3", "/m/b.mp4");
function sequence(name, id) {
    var lane = {name: "V1", transitions: {numItems: 0}, clips: {numItems: 0},
        overwriteClip: function (source, at) {
            require("fs").appendFileSync(PLACED, name + " " + source.name + " " + at + "\\n");
            this.clips[this.clips.numItems++] = {name: source.name, start: {seconds: at}, end: {seconds: at + 3},
                inPoint: {seconds: 0}, outPoint: {seconds: 3}, projectItem: source};
        }};
    return {name: name, sequenceID: id, projectItem: {nodeId: "p" + id}, timebase: "10160640000", end: "0",
        frameSizeHorizontal: 1920, frameSizeVertical: 1080, markers: {getFirstMarker: function () { return null; }},
        videoTracks: {numTracks: 1, 0: lane}, audioTracks: {numTracks: 0}};
}
var main = sequence("Main", "s1"), dup = sequence("Dup", "s2"), other = sequence("Dup", "s3");
var app = {project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 3, 0: a, 1: b, 2: copy}},
    sequences: {numSequences: 3, 0: main, 1: dup, 2: other}, activeSequence: main,
    openSequence: function (id) { this.activeSequence = {s1: main, s2: dup, s3: other}[id]; }}};
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class AddressingTest(unittest.TestCase):
    """Sequences and project items are found by id or by a reference only one of them answers to."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp(prefix="premiere-addressing-"))
        self.addCleanup(shutil.rmtree, folder)
        self.placed = folder / "placed.txt"
        self.placed.write_text("")
        self.jobs = 0
        relay = node_relay(f"var PLACED = {json.dumps(str(self.placed))};" + SHARED_NAMES)

        def counted(body, timeout):
            self.jobs += 1
            return relay(body, timeout)

        patch = mock.patch.object(host, "relay", counted)
        patch.start()
        self.addCleanup(patch.stop)

    def placements(self):
        return self.placed.read_text().splitlines()

    def test_a_sequence_is_found_by_its_id(self):
        self.assertEqual([s["id"] for s in host.inspect("s3", 60)["sequences"]], ["s3"])
        host.clip_place("s3", "/m/a.mp4", "video", 0, 2.0, None, None, "overwrite", 60)
        self.assertEqual(self.placements(), ["Dup a.mp4 2"])

    def test_a_name_two_sequences_share_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "2 sequences match Dup; give one of their ids: s2, s3"):
            host.clip_place("Dup", "/m/a.mp4", "video", 0, 2.0, None, None, "overwrite", 60)
        with self.assertRaisesRegex(ValueError, "2 sequences match Dup; give one of their ids: s2, s3"):
            clip_tools.fade("Dup", "video", 0, 1.0, None, 1, 0, 60)
        self.assertEqual(self.placements(), [])

    def test_a_project_item_is_found_by_its_id(self):
        listed = host.inspect(None, 60)
        self.assertEqual([(i["name"], i["id"]) for i in listed["items"]],
                         [("a.mp4", "i1"), ("b.mp4", "i2"), ("b take", "i3")])
        placed = host.clip_place(None, "i3", "video", 0, 4.0, None, None, "overwrite", 60)
        self.assertEqual(placed["clip"]["name"], "b take")
        self.assertEqual(self.placements(), ["Main b take 4"])

    def test_a_media_path_two_items_share_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "2 project items match /m/b.mp4; give one of their ids: i2, i3"):
            host.clip_place(None, "/m/b.mp4", "video", 0, 0.0, None, None, "overwrite", 60)
        self.assertEqual(self.placements(), [])

    def test_many_clips_are_placed_in_one_job(self):
        placed = host.clips_place("s1", [
            {"item": "/m/a.mp4", "at": 0.0, "kind": "video", "track": 0, "in_point": None, "out_point": None,
             "mode": "overwrite"},
            {"item": "i2", "at": 3.0, "kind": "video", "track": 0, "in_point": 0.5, "out_point": 2.0,
             "mode": "overwrite"}], 60)
        self.assertEqual(self.jobs, 1)
        self.assertEqual((placed["sequence"], [c["start"] for c in placed["clips"]]), ("Main", [0, 3]))
        self.assertEqual(self.placements(), ["Main a.mp4 0", "Main b.mp4 3"])

    def test_a_batch_with_a_missing_track_places_nothing(self):
        with self.assertRaisesRegex(RuntimeError, "No video track 2"):
            host.clips_place(None, [
                {"item": "i1", "at": 0.0, "kind": "video", "track": 0, "in_point": None, "out_point": None,
                 "mode": "overwrite"},
                {"item": "i1", "at": 3.0, "kind": "video", "track": 2, "in_point": None, "out_point": None,
                 "mode": "overwrite"}], 60)
        self.assertEqual(self.placements(), [])

    def test_clip_place_with_clips_takes_missing_fields_from_the_call(self):
        def entry(item, at, track=None):
            return {"item": item, "at": at, "kind": None, "track": track, "in_point": None, "out_point": None,
                    "mode": None}

        with self.assertRaisesRegex(RuntimeError, "No video track 2"):
            host.place("s1", None, None, "video", 2, None, None, "overwrite", [entry("i1", 0.0)], 60)
        placed = host.place("s1", None, None, "video", 2, None, None, "overwrite",
                            [entry("i1", 0.0, 0), entry("i2", 3.0, 0)], 60)
        self.assertEqual((self.jobs, [c["name"] for c in placed["clips"]]), (2, ["a.mp4", "b.mp4"]))
        self.assertEqual(self.placements(), ["Main a.mp4 0", "Main b.mp4 3"])
        with self.assertRaisesRegex(ValueError, "Give item and at, or clips"):
            host.place(None, "i1", None, "video", 0, None, None, "overwrite", [], 60)

    def test_a_copy_places_the_clips_own_item_when_its_file_is_imported_twice(self):
        placed_take = ("main.videoTracks[0].clips = {numItems: 1, 0: {name: 'b take', start: {seconds: 0}, "
                       "end: {seconds: 3}, inPoint: {seconds: 0}, outPoint: {seconds: 3}, projectItem: copy}};")
        stub = f"var PLACED = {json.dumps(str(self.placed))};" + SHARED_NAMES + placed_take
        with mock.patch.object(host, "relay", node_relay(stub)):
            copied = clip_tools.copy("s1", "video", 0, 1.0, None, 5.0, None, 60)
        self.assertEqual((copied["clip"]["name"], copied["clip"]["item_id"]), ("b take", "i3"))
        self.assertEqual(self.placements(), ["Main b take 5"])

    def test_a_clip_placed_off_the_frame_grid_is_found_on_the_frame_it_landed(self):
        snapped = ("var overwrite = main.videoTracks[0].overwriteClip; main.videoTracks[0].overwriteClip = "
                   "function (source, at) { overwrite.call(this, source, Math.round(at * 25) / 25); };")
        stub = f"var PLACED = {json.dumps(str(self.placed))};" + SHARED_NAMES + snapped
        with mock.patch.object(host, "relay", node_relay(stub)):
            placed = host.clip_place("s1", "i1", "video", 0, 5.015, None, None, "overwrite", 60)
        self.assertEqual((placed["clip"]["name"], placed["clip"]["start"]), ("a.mp4", 5.0))
        self.assertEqual(self.placements(), ["Main a.mp4 5"])

    def test_sequence_open_makes_the_sequence_active(self):
        self.assertEqual(host.sequence_open("s2", 60)["id"], "s2")

    def test_inspect_can_leave_out_items_and_tracks(self):
        listed = host.inspect(None, 60, items=False, tracks=False)
        self.assertEqual(listed["items"], [])
        self.assertEqual([(s["id"], s["active"], s["video"]) for s in listed["sequences"]],
                         [("s1", True, []), ("s2", False, []), ("s3", False, [])])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg is required")
@unittest.skipUnless(shutil.which("lsof"), "lsof is required")
class KeptUntilCheckedTest(unittest.TestCase):
    """Old outputs stay until every check that can refuse the call has passed; a written master is counted."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="premiere-kept-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.preset = self.root / "p.epr"
        self.preset.write_text("")

    def movie(self, name, source):
        path = self.root / name
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source, str(path)], check=True)
        return path

    def exported(self, made):
        """A relay that writes the master and the report as export.jsx does: one second at 25 fps."""
        def relay(body, timeout):
            args = json.loads(body.split("\n", 1)[0].removeprefix("var CAVI_ARGS = ").removesuffix(";"))
            shutil.copyfile(made, args["master"])
            Path(args["report"]).write_text(json.dumps({"errors": [], "warnings": [], "sequence": "S", "span": 1,
                                                        "fps": 25}))
            return "OK"
        return relay

    def test_cut_keeps_the_old_project_and_master_without_a_prores_preset(self):
        clip = self.movie("a.mov", "color=c=red:s=64x36:r=25:d=1")
        old = [self.root / name for name in ("cut.prproj", "cut.mov", "cut.report.json")]
        for path in old:
            path.write_text("kept")
        gone = {"CAVI_PREMIERE_APP": "/nonexistent/Premiere.app"}
        with mock.patch.dict(os.environ, gone), mock.patch.object(host, "relay", reached_the_app):
            with self.assertRaisesRegex(ValueError, "not an application"):
                host.cut(old[0], old[1], [{"file": str(clip), "start": 0, "in_point": 0, "out_point": 1}], None,
                         True, 60)
        self.assertEqual([path.read_text() for path in old], ["kept"] * 3)

    def test_encode_keeps_the_old_master_without_media_encoder(self):
        master = self.root / "m.mov"
        master.write_text("kept")
        gone = {"CAVI_MEDIA_ENCODER_APP": "/nonexistent/Encoder.app"}
        with mock.patch.dict(os.environ, gone), mock.patch.object(host, "relay", reached_the_app):
            with self.assertRaisesRegex(ValueError, "not an application"):
                host.encode(None, master, self.preset, "entire", True, 60)
        self.assertEqual(master.read_text(), "kept")

    def test_a_master_whose_container_keeps_no_frame_count_is_counted(self):
        with mock.patch.object(host, "relay", self.exported(self.movie("made.mkv", "color=c=red:s=64x36:r=25:d=1"))):
            result = host.export(None, self.root / "m.mkv", self.preset, "entire", False, 60)
        self.assertEqual((result["frames"], result["expected_frames"], result["complete"]), (25, 25, True))

    def test_a_master_without_video_is_judged_by_its_audio(self):
        with mock.patch.object(host, "relay", self.exported(self.movie("made.wav", "sine=d=1:r=48000"))):
            result = host.export(None, self.root / "m.wav", self.preset, "entire", False, 60)
        self.assertEqual((result["frames"], result["expected_frames"], result["complete"]), (25, 25, True))


class ProtocolFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_open_without_a_path_names_the_missing_argument(self):
        params = StdioServerParameters(command=sys.executable, args=["-m", "cavi_premiere_mcp.server"],
                                       env=dict(os.environ))
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            for action in ("open", "new"):
                reply = await client.call_tool("premiere_project", {"action": action})
                self.assertTrue(reply.is_error)
                self.assertIn(f"path is required for action={action}", reply.content[0].text)


class RefusedBeforeAppTest(unittest.TestCase):
    def test_infinite_and_nan_numbers_never_reach_the_script(self):
        with mock.patch.object(host, "relay", reached_the_app):
            for value in (float("inf"), float("nan")):
                with self.assertRaisesRegex(ValueError, "finite"):
                    host.invoke("razor", {"times": [value]})

    def test_a_frame_prefix_cannot_leave_the_folder(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(host, "relay", reached_the_app):
            for prefix in ("../x", "a/b", "", ".."):
                with self.assertRaisesRegex(ValueError, "prefix"):
                    host.frame_export(None, [1.0], folder, prefix, 60)

    def test_a_beat_grid_too_large_for_premiere_is_refused(self):
        with self.assertRaisesRegex(ValueError, "limit is 5000"):
            host.beat_grid(1000, 4, 0, 3600)
        with mock.patch.object(host, "relay", reached_the_app):
            with self.assertRaisesRegex(ValueError, "limit is 5000"):
                host.markers_add(None, [{"time": 0}] * 5001, None, 60)


def refusal(name, arguments):
    """The error the server sends for a call that fails before it reaches Premiere, and its message."""
    try:
        asyncio.run(mcp.call_tool(name, arguments))
    except ToolError as error:
        return failure(name, error).structured_content["error"], str(error)
    raise AssertionError(f"{name} succeeded")


class ContractTest(unittest.TestCase):
    """Arguments, missing inputs and an unapproved relay reach the caller as the error contract says."""

    real_relay = staticmethod(host.relay)

    def setUp(self):
        patch = mock.patch.object(host, "relay", reached_the_app)
        patch.start()
        self.addCleanup(patch.stop)

    def test_an_argument_the_call_does_not_use_is_refused(self):
        for name, arguments, text in [
            ("premiere_project", {"action": "save", "close_others": True}, "Not valid for action=save: close_others"),
            ("premiere_project", {"action": "save", "replace": True}, "replace needs path"),
            ("premiere_project", {"action": "close", "close_others": True}, "Not valid for action=close: close_others"),
            ("premiere_project", {"action": "open", "path": "/x.prproj", "replace": True},
             "Not valid for action=open: replace"),
            ("premiere_interchange", {"action": "xml", "path": "/a.xml", "bits": 24}, "Not valid for action=xml: bits"),
            ("premiere_interchange", {"action": "import_xml", "path": "/a.xml", "replace": True},
             "Not valid for action=import_xml: replace"),
            ("premiere_markers_edit", {"action": "list", "index": 0}, "Not valid for action=list: index"),
            ("premiere_markers_edit", {"action": "delete", "all": True, "name": "x"}, "Not valid for action=delete: name"),
            ("premiere_bins", {"action": "create", "name": "B", "items": ["a"]}, "Not valid for action=create: items"),
            ("premiere_bins", {"action": "rename", "name": "B", "new_name": "C", "force": True},
             "Not valid for action=rename: force"),
            ("premiere_clip_edit", {"position_index": 0, "enabled": False, "keep_linked": True},
             "keep_linked needs remove"),
            ("premiere_scene_detect", {"position_index": 0, "include_audio": True}, "include_audio needs apply=cuts"),
            ("premiere_scene_detect", {"position_index": 0, "engine": "premiere", "apply": "cuts", "threshold": 0.5},
             "Not valid for engine=premiere: threshold"),
            ("premiere_scene_detect", {"position_index": 0, "engine": "premiere", "apply": "cuts",
                                       "include_audio": True}, "Not valid for engine=premiere: include_audio"),
            ("premiere_scene_detect", {"position_index": 0, "engine": "premiere"},
             "engine=premiere needs apply=cuts or apply=markers"),
            ("premiere_import", {"files": ["/a.mp4"], "ae_project": "/a.aep"}, "exactly one of files or ae_project"),
            ("premiere_import", {"files": ["/a.mp4"], "comps": ["Main"]}, "comps needs ae_project"),
            ("premiere_import", {}, "exactly one of files or ae_project"),
            ("premiere_color", {"list_looks": True, "look": "Cinespace 100"}, "Not valid with list_looks: look"),
            ("premiere_color", {"position_index": 0}, "Give at least one color value, a look or list_looks"),
            ("premiere_effect_set", {"position_index": 0, "component": "Opacity", "list": True,
                                     "params": [{"name": "Opacity", "value": 50}]}, "list=true, not both"),
            ("premiere_effect_set", {"position_index": 0, "component": "Gaussian Blur", "remove": True, "list": True},
             "remove takes no params or list"),
            ("premiere_transition_add", {"position_index": 0, "remove": True, "frames": 8},
             "Not valid for action=remove: frames"),
            ("premiere_markers_edit", {"action": "update", "index": 0, "url": "https://x.test"},
             "type weblink needs url"),
            ("premiere_markers_edit", {"action": "update", "index": 0, "type": "weblink"}, "type weblink needs url"),
            ("premiere_clip_props", {"position_index": 0, "pan": 20}, "pan is for audio clips"),
            ("premiere_tracks", {"tracks": [{"kind": "video", "track": 0, "volume_db": -6}]},
             "volume_db is for audio tracks"),
        ]:
            with self.subTest(name=name, arguments=arguments):
                error, message = refusal(name, arguments)
                self.assertIn(text, message)
                self.assertEqual((error["code"], error["outcome"]), ("INVALID_ARGUMENT", "rejected"))

    def test_static_opacity_and_volume_take_the_keyframe_ranges(self):
        for arguments in ({"opacity": 150}, {"opacity": -1}, {"volume_db": 40}, {"volume_db": -200}):
            with self.subTest(arguments=arguments):
                error, message = refusal("premiere_clip_props", {"position_index": 0, **arguments})
                self.assertIn(next(iter(arguments)), message)
                self.assertEqual((error["code"], error["outcome"]), ("INVALID_ARGUMENT", "rejected"))

    def test_a_missing_input_file_is_not_found(self):
        for name, arguments in [("premiere_media_replace", {"item": "a", "path": "/nonexistent/x.mov"}),
                                ("premiere_project", {"action": "open", "path": "/nonexistent/p.prproj"}),
                                ("premiere_captions", {"file": "/nonexistent/c.srt"})]:
            with self.subTest(name=name):
                error, message = refusal(name, arguments)
                self.assertIn("/nonexistent/", message)
                self.assertEqual((error["code"], error["outcome"]), ("INPUT_NOT_FOUND", "rejected"))

    def test_a_relay_bridge_never_ran_is_rejected_as_not_approved(self):
        with tempfile.TemporaryDirectory() as box:
            patches = [mock.patch.object(host, name, value) for name, value in (
                ("relay", self.real_relay), ("MAILBOX", Path(box)), ("BRIDGE_PING", 0.2), ("bridge", lambda: Path("/b.app")),
                ("premiere", lambda: Path("/p.app")), ("running", lambda app: [1]), ("start", lambda app: None),
                ("bridge_age", lambda app: 900))]
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            error, message = refusal("premiere_inspect", {})
        self.assertIn("approve it in Bridge", message)
        self.assertEqual((error["code"], error["outcome"]), ("RELAY_NOT_APPROVED", "rejected"))

    def test_result_fields_a_tool_did_not_set_stay_off_the_wire(self):
        with tempfile.TemporaryDirectory() as folder:
            placed = Path(folder) / "placed.txt"
            stub = f"var PLACED = {json.dumps(str(placed))};" + SHARED_NAMES
            with mock.patch.object(host, "relay", node_relay(stub)):
                reply = asyncio.run(mcp.call_tool("premiere_clip_place", {"item": "i1", "at": 0, "sequence": "s1"}))
        self.assertFalse(reply.is_error)
        self.assertEqual(reply.structured_content["clip"]["name"], "a.mp4")
        self.assertNotIn("clips", reply.structured_content)


@unittest.skipUnless(shutil.which("node"), "node is required")
class OneCallAtATimeTest(unittest.TestCase):
    def test_two_copies_at_once_never_interleave_their_jobs(self):
        relay, jobs = node_relay(TWO_SEQUENCES), []

        def slow(body, timeout):
            args = json.loads(body.split("\n", 1)[0].removeprefix("var CAVI_ARGS = ").removesuffix(";"))
            jobs.append(("place" if "clips" in args else "inspect", args["sequence"]))
            time.sleep(0.3)
            return relay(body, timeout)

        start = threading.Barrier(2)

        def copy(sequence):
            start.wait()
            clip_tools.copy(sequence, "video", 0, 1.0, None, 5.0, None, 60)

        with mock.patch.object(host, "relay", slow):
            workers = [threading.Thread(target=copy, args=(s,)) for s in ("1", "2")]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertEqual(len(jobs), 4)
        self.assertEqual((jobs[0][1], jobs[2][1]), (jobs[1][1], jobs[3][1]), jobs)

    def test_a_lock_file_that_is_a_symbolic_link_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            link, target = Path(folder) / "cavi-premiere.lock", Path(folder) / "elsewhere"
            link.symlink_to(target)
            with mock.patch.object(host.ACCESS, "path", link), self.assertRaises(OSError):
                with host.exclusive(1):
                    pass
            self.assertFalse(target.exists())


LANES = """
function Time() { this.ticks = "0"; }
function lane(name, clips) {
    var made = {name: name, items: [], isLocked: function () { return false; }};
    Object.defineProperty(made, "clips", {get: function () {
        var list = {numItems: made.items.length}, i;
        for (i = 0; i < made.items.length; i++) { list[i] = made.items[i]; }
        return list;
    }});
    clips.forEach(function (c) {
        made.items.push({name: c[0], nodeId: c[0], start: {seconds: c[1]}, end: {seconds: c[2]},
            inPoint: {seconds: 0}, outPoint: {seconds: c[2] - c[1]}, disabled: false,
            getLinkedItems: function () { return null; },
            remove: function () {
                require("fs").appendFileSync(EDITS, "remove " + this.name + "\\n");
                made.items.splice(made.items.indexOf(this), 1);
            },
            move: function (t) {
                var by = Number(t.ticks) / 254016000000;
                require("fs").appendFileSync(EDITS, "move " + this.name + " " + by + "\\n");
                this.start = {seconds: this.start.seconds + by};
                this.end = {seconds: this.end.seconds + by};
            }});
    });
    return made;
}
"""

RIPPLE = LANES + """
var main = {name: "Main", sequenceID: "s1", projectItem: {nodeId: "p1"}, timebase: "10160640000", end: "0",
    videoTracks: {numTracks: 2, 0: lane("V1", [["A", 0, 2], ["B", 2, 4], ["C", 4, 6]]), 1: lane("V2", V2)},
    audioTracks: {numTracks: 0}};
var app = {project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 0}},
    sequences: {numSequences: 1, 0: main}, activeSequence: main, openSequence: function () {}}};
"""

# V1 and A1 at 25 fps; the QE razor is a no-op, so ranges are given on clip edges.
TIMELINE = LANES + """
function qeLane() { return {razor: function () {}}; }
var qe = {project: {getActiveSequence: function () { return {getVideoTrackAt: qeLane, getAudioTrackAt: qeLane}; }}};
var main = {name: "Main", sequenceID: "s1", projectItem: {nodeId: "p1"}, timebase: "10160640000",
    end: String(END * 254016000000), videoTracks: {numTracks: 1, 0: lane("V1", V1)},
    audioTracks: {numTracks: 1, 0: lane("A1", A1)}};
var app = {enableQE: function () {}, project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 0}},
    sequences: {numSequences: 1, 0: main}, activeSequence: main, openSequence: function () {}}};
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class RippleTest(unittest.TestCase):
    """A ripple remove shifts the later clips of every unlocked track by the removed clip's length."""

    def remove_b(self, v2):
        with tempfile.TemporaryDirectory() as folder:
            edits = Path(folder) / "edits.txt"
            edits.write_text("")
            stub = f"var EDITS = {json.dumps(str(edits))}, V2 = {json.dumps(v2)};" + RIPPLE
            with mock.patch.object(host, "relay", node_relay(stub)):
                try:
                    return host.clip_edit("s1", "video", 0, None, None, "B", {"remove": "ripple"}, 60), \
                        edits.read_text().splitlines()
                except RuntimeError as error:
                    return str(error), edits.read_text().splitlines()

    def test_a_ripple_that_would_overlap_a_clip_on_another_track_is_refused(self):
        refused, edits = self.remove_b([["X", 0, 5], ["Y", 5, 8]])
        self.assertIn("would move Y onto X", refused)
        self.assertEqual(edits, [])

    def test_a_ripple_with_room_on_every_track_moves_the_later_clips(self):
        done, edits = self.remove_b([["X", 0, 3], ["Y", 6, 8]])
        self.assertEqual(done["removed"]["name"], "B")
        self.assertEqual(edits, ["remove B", "move C -2", "move Y -2"])


@unittest.skipUnless(shutil.which("node"), "node is required")
class BatchTimelineTest(unittest.TestCase):
    """Closing gaps and cutting ranges move each later clip once, by all that was removed before it."""

    def edited(self, v1, call):
        a1 = [[name.lower(), start, end] for name, start, end in v1]
        with tempfile.TemporaryDirectory() as folder:
            edits = Path(folder) / "edits.txt"
            edits.write_text("")
            stub = (f"var EDITS = {json.dumps(str(edits))}, V1 = {json.dumps(v1)}, A1 = {json.dumps(a1)}, "
                    f"END = {v1[-1][2]};" + TIMELINE)
            with mock.patch.object(host, "relay", node_relay(stub)):
                return call(), edits.read_text().splitlines()

    def test_closing_gaps_moves_each_later_clip_once(self):
        done, edits = self.edited([["A", 0, 2], ["B", 3, 5], ["C", 6, 8]],
                                  lambda: timeline.gaps("s1", "close", 0, False, 60))
        self.assertEqual(edits, ["move B -1", "move C -2", "move b -1", "move c -2"])
        self.assertEqual((done["closed"], done["moved"], done["remaining"]), (2, 4, 0))

    def test_many_ranges_are_cut_in_one_job(self):
        clips = [[name, i, i + 1] for i, name in enumerate("ABCDE")]
        ranges = [{"start": 3, "end": 4}, {"start": 1, "end": 2}]
        done, edits = self.edited(clips, lambda: timeline.range_remove("s1", None, None, "extract", 60, ranges))
        self.assertEqual(edits, ["remove B", "remove D", "remove b", "remove d",
                                 "move C -1", "move E -2", "move c -1", "move e -2"])
        self.assertEqual(done["ranges"], [{"start": 1, "end": 2}, {"start": 3, "end": 4}])
        self.assertEqual((done["start"], done["end"], done["removed"], done["moved"]), (1, 4, 4, 4))
        done, edits = self.edited(clips, lambda: timeline.range_remove("s1", None, None, "lift", 60, ranges))
        self.assertEqual(edits, ["remove B", "remove D", "remove b", "remove d"])

    def test_ranges_that_overlap_or_come_with_start_are_refused_before_premiere(self):
        with mock.patch.object(host, "relay", reached_the_app):
            with self.assertRaisesRegex(ValueError, "1-3 s and 2-4 s overlap"):
                timeline.range_remove("s1", None, None, "extract", 60, [{"start": 2, "end": 4}, {"start": 1, "end": 3}])
            with self.assertRaisesRegex(ValueError, "not both"):
                timeline.range_remove("s1", 1, 2, "extract", 60, [{"start": 3, "end": 4}])
            with self.assertRaisesRegex(ValueError, "Give start and end, or ranges"):
                timeline.range_remove("s1", 1, None, "extract", 60)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
class SilenceTest(unittest.TestCase):
    """Silences come from the clip's media and land on the timeline through its speed and direction."""

    @staticmethod
    def talk(folder):
        talk = Path(folder) / "talk.wav"
        # Tone 0-2 s, silence 2-3.5 s, tone 3.5-5.5 s.
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=2", "-f", "lavfi",
                        "-i", "anullsrc=r=44100:cl=mono:d=1.5", "-f", "lavfi", "-i", "sine=f=660:d=2",
                        "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", str(talk)], check=True)
        return talk

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_extract_reports_the_silences_on_the_frame_grid_where_they_were_cut(self):
        with tempfile.TemporaryDirectory() as folder:
            talk, edits = self.talk(folder), Path(folder) / "edits.txt"
            edits.write_text("")
            # 2.1 s is frame 52.5 at 25 fps; the cut lands on frame 53, 2.12 s.
            v1 = [["A", 0, 2.12], ["B", 2.12, 3.4], ["C", 3.4, 5.5]]
            a1 = [[name.lower(), start, end] for name, start, end in v1]
            clip = {"name": "talk", "start": 0, "end": 5.5, "in_point": 0, "out_point": 5.5, "speed": 100,
                    "reversed": False, "media_path": str(talk)}
            listed = [{"name": "Main", "id": "s1", "fps": 25, "video": [], "audio": [{"clips": [clip]}]}]
            stub = (f"var EDITS = {json.dumps(str(edits))}, V1 = {json.dumps(v1)}, A1 = {json.dumps(a1)}, "
                    "END = 5.5;" + TIMELINE)
            with mock.patch.object(host, "inspect", lambda sequence, timeout, **_: {"sequences": listed}), \
                    mock.patch.object(host, "relay", node_relay(stub)):
                done = timeline.silence("s1", 0, 1, None, -35, 0.5, 0.1, "extract", 60)
            self.assertEqual(done["silences"], [{"start": 2.12, "end": 3.4}])
            self.assertEqual(edits.read_text().splitlines()[:2], ["remove B", "remove b"])

    def test_silences_follow_the_speed_and_direction_and_keep_the_pad(self):
        with tempfile.TemporaryDirectory() as folder:
            talk = self.talk(folder)
            for speed, reversed_, silences in ((100, False, [{"start": 12.1, "end": 13.4}]),
                                               (200, True, [{"start": 11.1, "end": 11.65}])):
                clip = {"name": "talk", "start": 10, "end": 10 + 5.5 * 100 / speed, "in_point": 0, "out_point": 5.5,
                        "speed": speed, "reversed": reversed_, "media_path": str(talk)}
                listed = [{"name": "S", "id": "s1", "fps": 25, "video": [], "audio": [{"clips": [clip]}]}]
                with self.subTest(speed=speed, reversed=reversed_), \
                        mock.patch.object(host, "inspect", lambda sequence, timeout, **_: {"sequences": listed}):
                    found = timeline.silence("s1", 0, 10.5, None, -35, 0.5, 0.1, "report", 60)
                    self.assertEqual(found["silences"], silences)


WHISPER_JSON = {"language": "en", "segments": [
    {"start": 0.5, "end": 2.0, "text": " Hello there",
     "words": [{"word": " Hello", "start": 0.5, "end": 1.0}, {"word": " there", "start": 1.2, "end": 2.0}]},
    {"start": 3.0, "end": 4.0, "text": " Bye",
     "words": [{"word": " Bye", "start": 3.0, "end": 4.0}]}]}


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
class TranscriptTest(unittest.TestCase):
    """Whisper's times land on the timeline through the clip's speed and direction, and the .srt carries them."""

    def transcribe(self, speed, reversed_, model="base"):
        with tempfile.TemporaryDirectory() as folder:
            talk, srt = SilenceTest.talk(folder), Path(folder) / "out" / "talk.srt"
            (Path(folder) / "model").mkdir()
            tool = Path(folder) / "bin" / ("mlx_audio.stt.generate" if model == "folder" else "whisper")
            tool.parent.mkdir()
            if model == "folder":
                model = str(Path(folder) / "model")
                # Like the real command: fails without the libomp variable, writes <output-path>.json.
                tool.write_text(f"#!{sys.executable}\nimport json, os, sys\nargs = sys.argv\n"
                                "if os.environ.get('KMP_DUPLICATE_LIB_OK') != 'TRUE' or "
                                "not os.path.isdir(args[args.index('--model') + 1]):\n    sys.exit(1)\n"
                                f"open(args[args.index('--output-path') + 1] + '.json', 'w').write(json.dumps("
                                f"{WHISPER_JSON!r}))\n")
            else:
                tool.write_text(f"#!{sys.executable}\nimport json, pathlib, sys\nargs = sys.argv\n"
                                "out = pathlib.Path(args[args.index('--output_dir') + 1]) / "
                                f"(pathlib.Path(args[1]).stem + '.json')\nout.write_text(json.dumps({WHISPER_JSON!r}))\n")
            tool.chmod(0o755)
            clip = {"name": "talk", "start": 10, "end": 10 + 5 * 100 / speed, "in_point": 0.5, "out_point": 5.5,
                    "speed": speed, "reversed": reversed_, "media_path": str(talk)}
            listed = [{"name": "S", "id": "s1", "fps": 25, "video": [], "audio": [{"clips": [clip]}]}]
            with mock.patch.object(host, "inspect", lambda sequence, timeout, **_: {"sequences": listed}), \
                    mock.patch.dict(os.environ, {"PATH": str(tool.parent) + ":" + os.environ["PATH"]}):
                found = timeline.transcript("s1", 0, 10.5, None, model, None, str(srt), False, 60)
            return found, srt.read_text(encoding="utf-8")

    def test_a_model_folder_runs_through_mlx_audio_on_a_retimed_clip(self):
        found, srt = self.transcribe(200, True, "folder")
        self.assertEqual([(w["word"], w["start"], w["end"]) for w in found["words"]],
                         [("Bye", 10.5, 11.0), ("there", 11.5, 11.9), ("Hello", 12.0, 12.25)])
        self.assertEqual(srt.splitlines()[1], "00:00:10,500 --> 00:00:11,000")

    def test_a_missing_model_folder_or_unknown_name_is_refused_before_the_app_is_reached(self):
        with mock.patch.object(host, "relay", reached_the_app), mock.patch.object(host, "inspect", reached_the_app):
            with self.assertRaisesRegex(FileNotFoundError, "No model folder"):
                timeline.transcript("s1", 0, 1, None, "/no/such/model", None, None, False, 60)
            with self.assertRaisesRegex(ValueError, "Unknown whisper model"):
                timeline.transcript("s1", 0, 1, None, "huge", None, None, False, 60)

    def test_the_model_defaults_to_the_environment_variable(self):
        with mock.patch.dict(os.environ, {"CAVI_WHISPER_MODEL": "/no/such/model"}), \
                self.assertRaisesRegex(FileNotFoundError, "No model folder"):
            timeline.transcript("s1", 0, 1, None, None, None, None, False, 60)

    def test_times_follow_the_clip_forward_at_normal_speed(self):
        found, srt = self.transcribe(100, False)
        self.assertEqual(found["language"], "en")
        self.assertEqual(found["segments"], [{"start": 10.5, "end": 12.0, "text": "Hello there"},
                                             {"start": 13.0, "end": 14.0, "text": "Bye"}])
        self.assertEqual([(w["word"], w["start"], w["end"]) for w in found["words"]],
                         [("Hello", 10.5, 11.0), ("there", 11.2, 12.0), ("Bye", 13.0, 14.0)])
        self.assertEqual(srt, "1\n00:00:10,500 --> 00:00:12,000\nHello there\n\n"
                              "2\n00:00:13,000 --> 00:00:14,000\nBye\n\n")

    def test_times_follow_the_clip_reversed_at_double_speed(self):
        found, srt = self.transcribe(200, True)
        self.assertEqual(found["segments"], [{"start": 10.5, "end": 11.0, "text": "Bye"},
                                             {"start": 11.5, "end": 12.25, "text": "Hello there"}])
        self.assertEqual([(w["word"], w["start"], w["end"]) for w in found["words"]],
                         [("Bye", 10.5, 11.0), ("there", 11.5, 11.9), ("Hello", 12.0, 12.25)])
        self.assertEqual(srt, "1\n00:00:10,500 --> 00:00:11,000\nBye\n\n"
                              "2\n00:00:11,500 --> 00:00:12,250\nHello there\n\n")

    def test_captions_without_srt_are_refused_before_the_app_is_reached(self):
        with mock.patch.object(host, "relay", reached_the_app), mock.patch.object(host, "inspect", reached_the_app):
            with self.assertRaisesRegex(ValueError, "captions needs srt"):
                timeline.transcript("s1", 0, 1, None, "base", None, None, True, 60)


ENCODER = """
var handlers = {};
var main = {name: "Main", sequenceID: "s1", projectItem: {nodeId: "p1"}, timebase: "10160640000",
    end: String(END * 254016000000), videoTracks: {numTracks: 0}, audioTracks: {numTracks: 0}};
var app = {project: {path: "/p.prproj", save: function () {}, sequences: {numSequences: 1, 0: main},
        activeSequence: main, openSequence: function () {}},
    encoder: {ENCODE_ENTIRE: 0, ENCODE_IN_TO_OUT: 1, ENCODE_WORKAREA: 2, launchEncoder: function () {},
        bind: function (name, handler) { handlers[name] = handler; },
        encodeSequence: function () { return "J1"; },
        startBatch: function () {
            if (handlers.onEncoderJobError) { handlers.onEncoderJobError("J1", "Encoding error (9007)"); }
        }}};
"""


@unittest.skipUnless(shutil.which("node") and shutil.which("ffprobe"), "node and ffprobe are required")
class EncodeTest(unittest.TestCase):
    """An encode that Media Encoder fails, or that has nothing to encode, ends without waiting for the file."""

    def encode(self, end):
        with tempfile.TemporaryDirectory() as folder:
            preset = Path(folder) / "p.epr"
            preset.write_text("")
            with mock.patch.object(host, "relay", node_relay(f"var END = {end};" + ENCODER)), \
                    mock.patch.object(host, "launch_encoder", lambda *_: None):
                with self.assertRaises(RuntimeError) as failed:
                    host.render("encode", None, Path(folder) / "m.mov", preset, "entire", False, 5)
        return str(failed.exception)

    def test_a_job_media_encoder_fails_ends_the_call_with_its_message(self):
        self.assertIn("Media Encoder could not encode", self.encode(3))
        self.assertIn("Encoding error (9007)", self.encode(3))

    def test_an_empty_sequence_is_refused(self):
        self.assertIn("Nothing to export: the entire range of Main is empty", self.encode(0))


MARKERS = """
function log(line) { require("fs").appendFileSync(EDITS, line + "\\n"); }
function Marker(time) {
    var end = {seconds: time};
    this.name = ""; this.comments = ""; this.start = {seconds: time}; this.type = "Comment"; this.color = 0;
    this.link = "";
    Object.defineProperty(this, "end", {get: function () { return end; },
        set: function (value) { end = {seconds: Number(value)}; }});
}
Marker.prototype.setColorByIndex = function (i) { this.color = i; log("color " + i); };
Marker.prototype.getColorByIndex = function () { return this.color; };
Marker.prototype.setTypeAsComment = function () { this.type = "Comment"; log("type Comment"); };
Marker.prototype.setTypeAsChapter = function () { this.type = "Chapter"; log("type Chapter"); };
Marker.prototype.setTypeAsSegmentation = function () { this.type = "Segmentation"; log("type Segmentation"); };
Marker.prototype.setTypeAsWebLink = function (url) { this.type = "WebLink"; this.link = url; log("type WebLink " + url); };
Marker.prototype.getWebLinkURL = function () { return this.link; };
var list = SEED.map(function (s) {
    var m = new Marker(s.t);
    m.color = s.color || 0; m.type = s.type || "Comment"; m.link = s.link || "";
    return m;
});
var markers = {
    createMarker: function (time) {
        var m = new Marker(time);
        list.push(m);
        list.sort(function (a, b) { return a.start.seconds - b.start.seconds; });
        return m;
    },
    deleteMarker: function (m) { list.splice(list.indexOf(m), 1); },
    getFirstMarker: function () { return list[0] || null; },
    getNextMarker: function (m) { return list[list.indexOf(m) + 1] || null; }};
Object.defineProperty(markers, "numMarkers", {get: function () { return list.length; }});
var main = {name: "Main", sequenceID: "s1", projectItem: {nodeId: "p1"}, timebase: "10160640000", end: "0",
    markers: markers, videoTracks: {numTracks: 0}, audioTracks: {numTracks: 0}};
var app = {project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 0}},
    sequences: {numSequences: 1, 0: main}, activeSequence: main, openSequence: function () {}}};
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class MarkerStyleTest(unittest.TestCase):
    """Markers take a color and a type, list them, and keep them when moved."""

    def run_markers(self, seed, call):
        with tempfile.TemporaryDirectory() as folder:
            edits = Path(folder) / "edits.txt"
            edits.write_text("")
            stub = f"var EDITS = {json.dumps(str(edits))}, SEED = {json.dumps(seed)};" + MARKERS
            with mock.patch.object(host, "relay", node_relay(stub)):
                return call(), edits.read_text().splitlines()

    def test_added_markers_take_their_color_and_type(self):
        _, edits = self.run_markers([], lambda: host.markers_add("s1", [
            {"time": 1, "color": 3, "type": "chapter"}, {"time": 2, "type": "weblink", "url": "https://x.test"}],
            None, 60))
        self.assertEqual(edits, ["color 3", "type Chapter", "type WebLink https://x.test"])

    def test_listed_markers_show_color_type_and_link(self):
        reply, _ = self.run_markers([{"t": 1, "color": 5, "type": "Chapter"},
                                     {"t": 2, "type": "WebLink", "link": "https://x.test"}],
                                    lambda: asyncio.run(mcp.call_tool("premiere_markers_edit",
                                                                      {"action": "list", "sequence": "s1"})))
        rows = [(m["color"], m["type"], m.get("url")) for m in reply.structured_content["markers"]]
        self.assertEqual(rows, [(5, "chapter", None), (0, "weblink", "https://x.test")])

    def test_a_moved_marker_keeps_its_color_and_type(self):
        reply, _ = self.run_markers([{"t": 1, "color": 5, "type": "Chapter"}],
                                    lambda: asyncio.run(mcp.call_tool("premiere_markers_edit", {
                                        "action": "update", "index": 0, "move_to": 4, "sequence": "s1"})))
        moved = reply.structured_content["updated"][0]
        self.assertEqual((moved["start"], moved["color"], moved["type"]), (4, 5, "chapter"))


SAVE_AS = """
function File(path) {
    this.fsName = path; this.name = path.split("/").pop(); this.exists = require("fs").existsSync(path); this.text = "";
}
File.prototype.remove = function () { require("fs").unlinkSync(this.fsName); return true; };
function project(path) {
    return {path: path, name: path.split("/").pop(), sequences: {numSequences: 0},
        saveAs: function (to) {
            require("fs").appendFileSync(EDITS, "saveAs " + to + "\\n");
            app.project = app.projects[0] = project(to);
            return true;
        }};
}
var app = {projects: {numProjects: 1}};
app.project = app.projects[0] = project(OLD);
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class SaveAsTest(unittest.TestCase):
    """save with a path saves the active project as that file, which then stays open in its place."""

    def save_as(self, target, replace=False):
        old = self.folder / "old.prproj"
        old.write_text("old")
        stub = f"var EDITS = {json.dumps(str(self.edits))}, OLD = {json.dumps(str(old))};" + SAVE_AS
        with mock.patch.object(host, "relay", node_relay(stub)):
            return host.project("save", str(target), replace, False, False, 60)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.edits = self.folder / "edits.txt"
        self.edits.write_text("")

    def test_save_as_a_new_file_keeps_that_file_open(self):
        target = self.folder / "new" / "copy.prproj"
        done = self.save_as(target)
        self.assertEqual((done["project"], done["saved_from"]), (str(target), str(self.folder / "old.prproj")))
        self.assertEqual(self.edits.read_text().splitlines(), [f"saveAs {target}"])

    def test_an_existing_file_is_kept_unless_replace(self):
        target = self.folder / "taken.prproj"
        target.write_text("keep")
        with self.assertRaisesRegex(ValueError, "Already exists"):
            self.save_as(target)
        self.assertEqual(target.read_text(), "keep")
        done = self.save_as(target, replace=True)
        self.assertEqual(done["project"], str(target))
        self.assertFalse(target.exists())

    def test_saving_as_the_active_project_path_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "save without path"):
            self.save_as(self.folder / "old.prproj", replace=True)
        self.assertEqual(self.edits.read_text(), "")


# One clip from source IN to OUT at SPEED: as in Premiere, its inPoint and outPoint read as source times divided
# by the speed. A 480 x 270 source with 2:1 pixels on a 640 x 360 square-pixel sequence.
RETIMED = """
function log(line) { require("fs").appendFileSync(EDITS, line + "\\n"); }
function Time() { this.ticks = "0"; }
Object.defineProperty(Time.prototype, "seconds", {get: function () { return Number(this.ticks) / 254016000000; }});
function at(seconds) { return {seconds: seconds}; }
function param(name) {
    var value = 0;
    return {displayName: name, setValue: function (v) { value = v; log("set " + name + " " + JSON.stringify(v)); },
        getValue: function () { return value; }, setTimeVarying: function () {},
        addKey: function (t) { log("key " + name + " " + t); }, setValueAtKey: function () {},
        getValueAtTime: function () { return value; }};
}
var ProjectItemType = {BIN: 1, ROOT: 2, CLIP: 3};
var item = {name: "m.mov", type: 3, nodeId: "m", range: [0, 6], getMediaPath: function () { return MEDIA; },
    getProjectMetadata: function () {
        return "<Column.Intrinsic.VideoInfo>480 x 270 (2.0)</Column.Intrinsic.VideoInfo>";
    },
    getInPoint: function () { return at(this.range[0]); }, getOutPoint: function () { return at(this.range[1]); },
    setInPoint: function (t) { this.range[0] = t; log("item in " + t); },
    setOutPoint: function (t) { this.range[1] = t; log("item out " + t); }};
function placed(start, from, to, speed) {
    return {name: "m.mov", nodeId: "c" + start, mediaType: "Video", projectItem: item, disabled: false,
        speed: speed, start: at(start), end: at(start + (to - from) / speed), inPoint: at(from / speed),
        outPoint: at(to / speed), getSpeed: function () { return this.speed; },
        isSpeedReversed: function () { return REVERSED; }, getLinkedItems: function () { return null; },
        components: {numItems: 2, 0: {displayName: "Opacity", properties: {numItems: 1, 0: param("Opacity")}},
            1: {displayName: "Motion", properties: {numItems: 2, 0: param("Scale"), 1: param("Position")}}}};
}
var items = [placed(0, IN, OUT, SPEED)];
var lane = {name: "V1", transitions: {numItems: 0}, isLocked: function () { return false; },
    overwriteClip: function (source, start) {
        log("place " + start);
        items.push(placed(start, source.range[0], source.range[1], 1));
    }};
Object.defineProperty(lane, "clips", {get: function () {
    var list = {numItems: items.length}, i;
    for (i = 0; i < items.length; i++) { list[i] = items[i]; }
    return list;
}});
var sequence = {name: "S", sequenceID: "s1", projectItem: {nodeId: "p1"}, timebase: "10160640000", end: "0",
    frameSizeHorizontal: 640, frameSizeVertical: 360, markers: {getFirstMarker: function () { return null; }},
    getSettings: function () { return {videoPixelAspectRatio: "1:1", videoDisplayFormat: 100}; },
    videoTracks: {numTracks: 1, 0: lane}, audioTracks: {numTracks: 0}};
var app = {project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 1, 0: item}},
    sequences: {numSequences: 1, 0: sequence}, activeSequence: sequence, openSequence: function () {}},
    enableQE: function () {}};
var qe = {project: {getActiveSequence: function () {
    return {getVideoTrackAt: function () {
        return {numItems: items.length, getItemAt: function (i) {
            var dom = items[i];
            return {type: "Clip", speed: dom.speed, setSpeed: function (ratio, code, reverse, pitch, ripple) {
                var from = dom.inPoint.seconds * dom.speed, length = dom.end.seconds - dom.start.seconds;
                log("setSpeed " + ratio + " " + code + " " + reverse + " " + ripple);
                dom.speed = ratio;
                dom.inPoint = at(from / ratio);
                dom.outPoint = at((from + length * ratio) / ratio);
                return true;
            }};
        }};
    }};
}}};
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class RetimedClipTest(unittest.TestCase):
    """A clip at 200% plays two source seconds per timeline second; keys, cuts, copies and slips follow that."""

    def stub(self, source_in=2, source_out=6, speed=2, reversed_=False, media="/m.mov"):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.edits = Path(folder.name) / "edits.txt"
        self.edits.write_text("")
        stub = (f"var EDITS = {json.dumps(str(self.edits))}, MEDIA = {json.dumps(media)}, IN = {source_in}, "
                f"OUT = {source_out}, SPEED = {speed}, REVERSED = {json.dumps(reversed_)};" + RETIMED)
        patch = mock.patch.object(host, "relay", node_relay(stub))
        patch.start()
        self.addCleanup(patch.stop)

    def lines(self, prefix):
        return [line for line in self.edits.read_text().splitlines() if line.startswith(prefix)]

    def test_keyframes_land_at_the_source_time_of_their_timeline_offset(self):
        self.stub()
        host.clip_props("s1", "video", 0, None, 0, {}, [{"time": 0, "opacity": 0}, {"time": 1, "opacity": 100}], 60)
        self.assertEqual(self.lines("key"), ["key Opacity 2", "key Opacity 4"])

    def test_keyframes_on_a_reversed_clip_are_refused(self):
        self.stub(reversed_=True)
        with self.assertRaisesRegex(RuntimeError, "reversed"):
            host.clip_props("s1", "video", 0, None, 0, {}, [{"time": 0, "opacity": 0}], 60)
        self.assertEqual(self.lines("key"), [])

    def test_inspect_reports_the_source_range_and_the_speed(self):
        self.stub()
        clip = host.inspect("s1", 60, items=False)["sequences"][0]["video"][0]["clips"][0]
        self.assertEqual((clip["in_point"], clip["out_point"], clip["speed"], clip["reversed"]), (2, 6, 200, False))

    def test_a_copy_keeps_the_source_range_and_the_speed(self):
        self.stub()
        clip = clip_tools.copy("s1", "video", 0, None, 0, 10.0, None, 60)["clip"]
        self.assertEqual(self.lines("item")[:2], ["item in 2", "item out 4"])
        self.assertEqual(self.lines("place"), ["place 10"])
        self.assertEqual(self.lines("setSpeed"), ["setSpeed 2 00:00:02:00 false false"])
        self.assertEqual((clip["start"], clip["end"], clip["in_point"], clip["out_point"], clip["speed"]),
                         (10, 12, 2, 6, 200))

    def test_a_slip_moves_the_source_by_source_seconds(self):
        self.stub(source_in=1, source_out=3)
        done = clip_tools.slip("s1", "video", 0, None, 0, 1.0, None, False, 60)
        self.assertEqual((done["before"], done["after"]),
                         ({"in_point": 1, "out_point": 3}, {"in_point": 2, "out_point": 4}))

    def test_a_fit_counts_the_source_pixel_aspect(self):
        self.stub()
        done = host.clip_fit("s1", 0, None, 0, "fit", 60)
        self.assertEqual((done["scale"], done["pixel_aspect"]), (66.67, 2))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_scene_cuts_follow_the_speed_and_direction(self):
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / "six.mov"
            colors = [f"color=c={c}:s=160x90:r=25:d=1" for c in ("red", "blue", "green") * 2]
            subprocess.run(["ffmpeg", "-loglevel", "error", *sum((["-f", "lavfi", "-i", c] for c in colors), []),
                            "-filter_complex", "".join(f"[{i}]" for i in range(6)) + "concat=n=6:v=1:a=0",
                            str(movie)], check=True)
            # Cuts at source 1, 2, 4 and 5 s; the clip plays 1.5 to 5.5 s.
            for reversed_, cuts in ((False, [0.25, 1.25, 1.75]), (True, [0.25, 0.75, 1.75])):
                with self.subTest(reversed=reversed_):
                    self.stub(source_in=1.5, source_out=5.5, reversed_=reversed_, media=str(movie))
                    self.assertEqual(host.scene_detect("s1", 0, None, 0, 0.3, "report", False, 60)["cuts"], cuts)


# Two clips on V1 sharing one source; "other" (0-5 s) is selected, "target" (10-13 s) is addressed. The job's
# selection and the final selection are written to EDITS.
SELECTABLE = """
var ProjectItemType = {BIN: 1, ROOT: 2, CLIP: 3};
var DATA = fs.existsSync(STATE) ? JSON.parse(fs.readFileSync(STATE, "utf8"))
    : {clips: [["other", "o", 0, 5, 0, true], ["target", "t", 10, 13, 0, false]], marks: []};
var MARKS = DATA.marks.map(function (t) { return {start: {seconds: t}}; });
var markers = {getFirstMarker: function () { return MARKS[0] || null; },
    getNextMarker: function (m) { return MARKS[MARKS.indexOf(m) + 1] || null; }};
var source = {name: "a.mp4", type: 3, nodeId: "m", getMediaPath: function () { return "/m/a.mp4"; },
    getMarkers: function () { return markers; }};
function piece(name, id, from, to, inAt) {
    return {name: name, nodeId: id, start: {seconds: from}, end: {seconds: to}, inPoint: {seconds: inAt},
        outPoint: {seconds: inAt + to - from}, projectItem: source, selected: false,
        components: {numItems: 0}, getSpeed: function () { return 1; }, isSpeedReversed: function () { return false; },
        isSelected: function () { return this.selected; }, setSelected: function (on) { this.selected = on; }};
}
var clips = DATA.clips.map(function (c) {
    var made = piece(c[0], c[1], c[2], c[3], c[4]);
    made.selected = c[5];
    return made;
});
var lane = {name: "V1"};
Object.defineProperty(lane, "clips", {get: function () {
    var list = {numItems: clips.length};
    clips.forEach(function (c, i) { list[i] = c; });
    return list;
}});
function chosen() {
    return clips.filter(function (c) { return c.selected; }).map(function (c) { return c.name; }).join(",");
}
process.on("exit", function () {
    fs.appendFileSync(EDITS, "selected " + chosen() + "\\n");
    fs.writeFileSync(STATE, JSON.stringify({marks: MARKS.map(function (m) { return m.start.seconds; }),
        clips: clips.map(function (c) {
            return [c.name, c.nodeId, c.start.seconds, c.end.seconds, c.inPoint.seconds, c.selected];
        })}));
});
var main = {name: "Main", sequenceID: "s1", projectItem: {nodeId: "p"}, timebase: "10160640000", end: "0",
    videoTracks: {numTracks: 1, 0: lane}, audioTracks: {numTracks: 0},
    performSceneEditDetectionOnSelection: function (action) {
        fs.appendFileSync(EDITS, "ran " + action + " on " + chosen() + "\\n");
        if (action === "ApplyCuts") {
            var head = piece("target", "t", 10, 11, 0);
            head.selected = true;
            clips.splice(1, 1, head, piece("target", "n1", 11, 12, 1), piece("target", "n2", 12, 13, 2));
        } else {
            MARKS.push({start: {seconds: 1}}, {start: {seconds: 2}});
        }
        return true;
    }};
var app = {project: {path: "/p.prproj", rootItem: {type: 2, children: {numItems: 0}},
    sequences: {numSequences: 1, 0: main}, activeSequence: main, openSequence: function () {},
    getAllLumetriPresetsList: function () { return ["Cinespace 100", "Cinespace 25"]; },
    applyLumetriPreset: function (name) {
        fs.appendFileSync(EDITS, "look " + name + " on " + chosen() + "\\n");
        clips.forEach(function (c) {
            if (c.selected) { c.components[c.components.numItems++] = {displayName: "Lumetri Color"}; }
        });
        return true;
    }}};
"""

# A project whose AE import adds one item per composition of the .aep, as Premiere names them.
AE_PROJECT = """
var ProjectItemType = {BIN: 1, ROOT: 2, CLIP: 3};
var root = {type: 2, name: "Root", nodeId: "r", children: {numItems: 0}};
root.createBin = function (name) {
    var made = {type: 1, name: name, nodeId: "b" + root.children.numItems, children: {numItems: 0}};
    root.children[root.children.numItems++] = made;
    return made;
};
var KNOWN = ["Main", "Pre"];
function add(bin, name) {
    var n = bin.children.numItems;
    bin.children[bin.children.numItems++] = {type: 3, name: name + "/x.aep", nodeId: "c" + name,
        getMediaPath: function () { return "/m/x.aep"; }};
}
var app = {project: {path: "/p.prproj", rootItem: root, sequences: {numSequences: 0},
    importAllAEComps: function (path, bin) { KNOWN.forEach(function (name) { add(bin, name); }); },
    importAEComps: function (path, names, bin) {
        names.forEach(function (name) { if (KNOWN.indexOf(name) >= 0) { add(bin, name); } });
    }}};
"""


@unittest.skipUnless(shutil.which("node"), "node is required")
class PremiereMlTest(unittest.TestCase):
    def stub(self, body):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.edits = Path(folder.name) / "edits.txt"
        self.edits.write_text("")
        self.aep = Path(folder.name) / "x.aep"
        self.aep.write_text("")
        state = Path(folder.name) / "state.json"
        patch = mock.patch.object(host, "relay", node_relay(
            f"var EDITS = {json.dumps(str(self.edits))}, STATE = {json.dumps(str(state))};" + body))
        patch.start()
        self.addCleanup(patch.stop)

    def lines(self):
        return self.edits.read_text().splitlines()

    def assert_the_selection_followed_the_detection(self, ran):
        """The detection saw the addressed clip alone; the first selection was back when the last job ended."""
        lines = self.lines()
        self.assertEqual([line for line in lines if line.startswith("ran")], [ran])
        selected = [line for line in lines if line.startswith("selected")]
        self.assertEqual((set(selected[:-1]), selected[-1]), ({"selected target"}, "selected other"))

    def test_premiere_cuts_run_on_the_addressed_clip_alone_and_the_selection_comes_back(self):
        self.stub(SELECTABLE)
        done = host.scene_detect(None, 0, None, 1, None, "cuts", False, 60, "premiere")
        self.assertEqual((done["cuts"], done["clips_after"], done["applied"]), ([11, 12], 3, "cuts"))
        self.assert_the_selection_followed_the_detection("ran ApplyCuts on target")

    def test_premiere_markers_are_read_back_as_timeline_seconds(self):
        self.stub(SELECTABLE)
        done = host.scene_detect(None, 0, None, 1, None, "markers", False, 60, "premiere")
        self.assertEqual((done["cuts"], done["markers"]), ([11, 12], 2))
        self.assert_the_selection_followed_the_detection("ran CreateMarkers on target")

    def test_a_look_applies_to_the_addressed_clip_alone(self):
        self.stub(SELECTABLE)
        done = clip_tools.color(None, 0, None, 1, {}, 60, "Cinespace 25")
        self.assertEqual((done["clip"], done["look"]), ("target", "Cinespace 25"))
        self.assertEqual(self.lines(), ["look Cinespace 25 on target", "selected other"])

    def test_the_looks_are_listed_and_an_unknown_one_is_refused(self):
        self.stub(SELECTABLE)
        self.assertEqual(clip_tools.color(None, 0, None, None, {}, 60, None, True)["looks"],
                         ["Cinespace 100", "Cinespace 25"])
        with self.assertRaisesRegex(RuntimeError, "no look named Nope"):
            clip_tools.color(None, 0, None, 1, {}, 60, "Nope")
        self.assertEqual(self.lines(), ["selected other", "selected other"])

    def test_every_composition_of_an_after_effects_project_is_imported_with_its_id(self):
        self.stub(AE_PROJECT)
        done = host.import_files(None, "AE", 60, str(self.aep))
        self.assertEqual([(i["name"], i["id"]) for i in done["imported"]],
                         [("Main/x.aep", "cMain"), ("Pre/x.aep", "cPre")])

    def test_named_compositions_only_and_an_unknown_one_fails(self):
        self.stub(AE_PROJECT)
        done = host.import_files(None, None, 60, str(self.aep), ["Pre"])
        self.assertEqual([i["name"] for i in done["imported"]], ["Pre/x.aep"])
        with self.assertRaisesRegex(RuntimeError, "imported no compositions"):
            host.import_files(None, None, 60, str(self.aep), ["Nope"])


class MailboxTest(unittest.TestCase):
    def test_the_mailbox_is_private_to_its_user(self):
        with tempfile.TemporaryDirectory() as folder:
            for box in (Path(folder) / "new", Path(folder) / "shared"):
                if box.name == "shared":
                    box.mkdir()
                    os.chmod(box, 0o755)
                with self.assertRaises(TimeoutError):
                    host.mailbox_send("premierepro", "1", 0.1, box=box)
                self.assertEqual(box.stat().st_mode & 0o777, 0o700, box.name)


class TimeoutTest(unittest.TestCase):
    """timeout bounds the whole call, not each wait inside it."""

    def test_an_export_that_never_reports_fails_by_its_timeout(self):
        with tempfile.TemporaryDirectory() as folder:
            def answer_late(body, timeout):
                time.sleep(1)
                return "timed out"

            began = time.monotonic()
            with mock.patch.object(host, "relay", answer_late), self.assertRaisesRegex(RuntimeError, "job failed"):
                host.finish("1", Path(folder) / "r.json", Path(folder) / "m.mov", 1.5)
        self.assertLess(time.monotonic() - began, 2.2)

    def test_a_premiere_that_never_answers_fails_by_the_call_timeout(self):
        patches = [mock.patch.object(host, name, value) for name, value in (
            ("bridge", lambda: Path("/b.app")), ("premiere", lambda: Path("/p.app")), ("running", lambda app: [1]),
            ("start", lambda app: None), ("bridge_age", lambda app: 900), ("READY_TIMEOUT", 4),
            ("send", lambda body, timeout, target="premierepro", wait=None: "busy"))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        began = time.monotonic()
        with self.assertRaises(host.NotReady):
            host.relay("1", 1)
        self.assertLess(time.monotonic() - began, 1.7)


class StatusTest(unittest.TestCase):
    def test_a_missing_application_is_reported_not_raised(self):
        gone = {"CAVI_PREMIERE_APP": "/nonexistent/Premiere.app", "CAVI_BRIDGE_APP": "/nonexistent/Bridge.app",
                "CAVI_MEDIA_ENCODER_APP": "/nonexistent/Encoder.app"}
        with mock.patch.dict(os.environ, gone):
            found = host.status()
        for name in ("premiere", "bridge", "media_encoder"):
            self.assertIsNone(found[name]["app"])
            self.assertIn("not an application", found[name]["error"])
        self.assertIsNone(found["prores_preset"])

    def test_every_major_version_is_found(self):
        with tempfile.TemporaryDirectory() as folder:
            for name, identifier in (("Premiere.app", "com.adobe.PremierePro.27"),
                                     ("Encoder.app", "com.adobe.ame.application.27")):
                (Path(folder) / name / "Contents/MacOS").mkdir(parents=True)
                (Path(folder) / name / "Contents/MacOS/app").write_text("")
                (Path(folder) / name / "Contents/Info.plist").write_bytes(plistlib.dumps(
                    {"CFBundleIdentifier": identifier, "CFBundleExecutable": "app",
                     "CFBundleShortVersionString": "27.0.0"}))
            named = {"CAVI_PREMIERE_APP": f"{folder}/Premiere.app", "CAVI_MEDIA_ENCODER_APP": f"{folder}/Encoder.app"}
            with mock.patch.dict(os.environ, named):
                found = host.status()
        self.assertEqual([found[name]["version"] for name in ("premiere", "media_encoder")], ["27.0.0", "27.0.0"])

    def test_presets_are_listed_without_premiere(self):
        with mock.patch.dict(os.environ, {"CAVI_PREMIERE_APP": "/nonexistent/Premiere.app"}):
            found = host.all_presets()
        self.assertEqual(set(found), {"export", "sequence"})
        self.assertEqual([p for kind in found.values() for p in kind if p["source"] == "premiere"], [])


class SceneDetectTest(unittest.TestCase):
    def inspected(self, sequences):
        return mock.patch.object(host, "inspect", lambda sequence, timeout, **_: {"sequences": sequences})

    def test_an_empty_project_is_a_clear_error(self):
        with self.inspected([]):
            with self.assertRaisesRegex(ValueError, "no sequence"):
                host.scene_detect(None, 0, 1.0, None, 0.3, "report", False, 60)

    def test_a_missing_track_or_position_is_a_clear_error(self):
        lane = {"index": 0, "name": "V1", "clips": [], "transitions": []}
        with self.inspected([{"name": "S", "video": [lane], "audio": []}]):
            with self.assertRaisesRegex(ValueError, "No video track 3"):
                host.scene_detect(None, 3, 1.0, None, 0.3, "report", False, 60)
            with self.assertRaisesRegex(ValueError, "No clip at position 2"):
                host.scene_detect(None, 0, None, 2, 0.3, "report", False, 60)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_an_unreadable_movie_is_an_error_not_an_empty_list(self):
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / "broken.mov"
            movie.write_text("not a movie")
            with self.assertRaisesRegex(RuntimeError, "ffmpeg could not read"):
                host.scene_times(movie, 0.3)


class RelayFailureTest(unittest.TestCase):
    def test_a_job_that_cannot_start_fails_at_once_with_its_cause(self):
        def cannot_start(body, timeout):
            raise RuntimeError("Adobe Bridge did not launch: no such application")

        with mock.patch.object(host, "relay", cannot_start):
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "did not launch"):
                host.finish("", Path(tempfile.gettempdir()) / "no-report.json", Path("/nonexistent/m.mov"), 5)
            self.assertLess(time.monotonic() - started, 2)

    def test_a_script_that_throws_is_a_tool_error(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "throws.jsx"
            script.write_text("throw new Error('boom');")
            with mock.patch.object(host, "relay", lambda body, timeout: host.FAILED + "Error: boom"):
                with self.assertRaisesRegex(RuntimeError, "Premiere script failed: Error: boom"):
                    host.run_script(script, {}, None, 60)

    def test_mailbox_files_of_calls_that_are_gone_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            box = Path(folder)
            stale, fresh = box / "old.reply", box / "new.reply"
            stale.write_text("ok\nlate answer")
            fresh.write_text("ok\nanswer for a running call")
            week = time.time() - 7 * 24 * 3600
            os.utime(stale, (week, week))
            with self.assertRaises(host.NotReady):
                host.mailbox_send("premierepro", "'ready'", 5, wait=0.1, box=box)
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())


@unittest.skipUnless(shutil.which("node"), "node is required")
class ReportWriterTest(unittest.TestCase):
    def run_tool(self, writable):
        """tail.jsx on a File whose open() succeeds or fails, as ExtendScript's does."""
        harness = f"""
        var written = null;
        function File(path) {{
            this.path = path;
            this.open = function () {{ return {str(writable).lower()}; }};
            this.write = function (text) {{ written = text; return true; }};
            this.close = function () {{ return true; }};
        }}
        var CAVI_ARGS = {{report: "/report.json"}};
        function run(A, report) {{}}
        """
        text = harness + (JSX / "lib.jsx").read_text() + (JSX / "tail.jsx").read_text()
        result = subprocess.run(["node", "-e", f"process.stdout.write(String(eval({text!r})))"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_a_report_that_cannot_be_written_is_an_error_answer(self):
        self.assertEqual(self.run_tool(True), "OK")
        self.assertRegex(self.run_tool(False), "^ERROR Cannot write the report")


class SlowBridgeTest(unittest.TestCase):
    """A Bridge that started moments ago is loading, not missing its approval."""

    def relay_after(self, age, answers):
        sends = iter(answers)

        def send(body, timeout, target="premierepro", wait=None):
            answer = next(sends)
            if isinstance(answer, Exception):
                raise answer
            return answer

        patches = [mock.patch.object(host, name, value) for name, value in (
            ("bridge", lambda: Path("/b.app")), ("premiere", lambda: Path("/p.app")), ("running", lambda app: [1]),
            ("start", lambda app: None), ("bridge_age", lambda app: age), ("send", send),
            ("send_file", lambda body, timeout, target: "done"), ("sleep", None))
            if name != "sleep"]
        with mock.patch.object(host.time, "sleep", lambda seconds: None):
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            return host.relay("1", 30)

    def test_a_young_bridge_is_waited_for(self):
        self.assertEqual(self.relay_after(20, [host.NotReady(host.APPROVAL), "ready"]), "done")

    def test_an_old_bridge_that_stays_silent_asks_for_approval(self):
        with self.assertRaisesRegex(host.NotReady, "approve it in Bridge"):
            self.relay_after(900, [host.NotReady(host.APPROVAL)])


class StalledRelayTest(unittest.TestCase):
    """A relay that answered in this Bridge and then stops picking up jobs has stalled; it is not unapproved."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.box, self.quits, self.quit_works = Path(folder.name), [], True
        self.bridge = {"up": True, "started": time.time() - 900, "relaying": True}
        stop = threading.Event()
        self.addCleanup(stop.set)

        def relay_task():
            # The startup script's task: answer each job until it stalls.
            while not stop.is_set():
                for job in self.box.glob("*.job"):
                    if not self.bridge["relaying"]:
                        break
                    body = job.read_text(encoding="utf-8").partition("\n")[2]
                    job.unlink()
                    part = job.with_suffix(".part")
                    part.write_text("ok\n" + ("ready" if body == "'ready'" else "done"), encoding="utf-8")
                    part.rename(job.with_suffix(".reply"))
                time.sleep(0.01)

        def quit_bridge(args, timeout, **kwargs):
            self.quits.append(args)
            if not self.quit_works:
                return Result(1, "", "Adobe Bridge got an error: User canceled. (-128)")
            self.bridge["up"] = False
            return Result(0, "", "")

        def start(app):
            if not self.bridge["up"]:
                self.bridge.update(up=True, started=time.time(), relaying=True)

        threading.Thread(target=relay_task, daemon=True).start()
        for name, value in (("MAILBOX", self.box), ("BRIDGE_PING", 0.3), ("BRIDGE_LAUNCH", 0.3),
                            ("bridge", lambda: Path("/b.app")), ("premiere", lambda: Path("/p.app")),
                            ("running", lambda app: [1] if self.bridge["up"] else []), ("start", start),
                            ("bridge_age", lambda app: time.time() - self.bridge["started"]),
                            ("run_sync", quit_bridge)):
            patch = mock.patch.object(host, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_stalled_relay_is_restarted_and_the_call_goes_on(self):
        self.assertEqual(host.relay("1", 30), "done")
        self.bridge["relaying"] = False
        self.assertEqual(host.relay("1", 30), "done")
        self.assertEqual(len(self.quits), 1)
        self.assertIn("to quit", self.quits[0][-1])

    def test_a_bridge_that_will_not_quit_is_named_as_stalled(self):
        self.quit_works = False
        host.relay("1", 30)
        self.bridge["relaying"] = False
        with self.assertRaisesRegex(host.NotReady, "stopped picking up jobs") as caught:
            host.relay("1", 30)
        self.assertEqual(caught.exception.error_code, "RELAY_STALLED")
