from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buildctl import attempts, markdown_links, publication, prompts, workflow
from buildctl.layout import RunLayout
from buildctl.verification import solution_digest


class Publication(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run = self.root / "staging"
        self.first = self.run / "attempts/1"
        self.source = self.first / "artifacts"
        self.images = self.root / "images"
        (self.source / "images").mkdir(parents=True)
        (self.source / "images/map.svg").write_text("original")
        (self.source / "images/key.svg").write_text("key")
        (self.first / "solution.md").write_text("reviewed")
        (self.first / "routing.json").write_text('{"outcome":"PASS","route_request":"PASS"}')
        publication.publish(self.run, self.first, self.first)

    def test_architecture_design_name_respects_existing_files_and_publications(self):
        source = self.source / "architecture-solutions.md"
        source.write_text("Detailed design")
        marker = self.first / "publication.json"
        marker.unlink()
        destinations = publication.destinations(self.run, self.first, self.first)
        self.assertEqual(destinations[source], self.root / "design.md")
        other = self.source / "design.md"
        other.write_text("Separate design")
        destinations = publication.destinations(self.run, self.first, self.first)
        self.assertEqual(destinations[source], self.root / "builder-design.md")
        self.assertEqual(destinations[other], self.root / "design.md")
        marker.write_text('{"entries":{"architecture-solutions.md":"file"}}')
        destinations = publication.destinations(self.run, self.first, self.first)
        self.assertEqual(destinations[source], self.root / source.name)

    def test_goal_filename_is_reserved_for_the_run_copy(self):
        source = self.source / "goal.md"
        source.write_text("Builder deliverable")
        destinations = publication.destinations(self.run, self.first, self.first)
        self.assertEqual(destinations[source], self.root / "builder-goal.md")
        (self.first / "publication.json").write_text('{"entries":{"goal.md":"file"}}')
        self.assertEqual(publication.destinations(self.run, self.first, self.first)[source], self.root / "goal.md")

    def test_restore_missing_child_keeps_user_edits(self):
        (self.images / "map.svg").unlink()
        (self.images / "key.svg").write_text("edited")
        (self.images / "notes").write_text("mine")
        for _ in range(2):
            publication.publish(self.run, self.first, self.first)
        self.assertEqual((self.images / "map.svg").read_text(), "original")
        self.assertEqual((self.images / "key.svg").read_text(), "edited")
        self.assertEqual((self.images / "notes").read_text(), "mine")

    def test_recovery_publishes_from_validated_snapshot(self):
        (self.first / "build.md").write_text("draft")
        fingerprint = solution_digest(self.first)
        accepted = publication.artifact_digest(b"reviewed", fingerprint)
        (self.images / "map.svg").unlink()
        original = publication.accepted_artifact

        def change_source(*args):
            data = original(*args)
            (self.source / "images/map.svg").write_text("changed outside snapshot")
            return data

        with patch.object(publication, "accepted_artifact", side_effect=change_source):
            publication.publish(self.run, self.first, self.first, accepted=accepted,
                                solution_fingerprint=fingerprint)
        self.assertEqual((self.images / "map.svg").read_text(), "original")
        self.assertEqual((self.source / "images/map.svg").read_text(), "changed outside snapshot")

    def test_conflicting_directory_and_link_are_never_followed(self):
        original = self.root / "original"
        self.images.rename(original)
        self.images.symlink_to(original)
        with self.assertRaisesRegex(ValueError, "real directory"):
            publication.publish(self.run, self.first, self.first)
        self.images.unlink()
        self.images.write_text("mine")
        with self.assertRaisesRegex(ValueError, "real directory"):
            publication.publish(self.run, self.first, self.first)
        self.assertEqual(self.images.read_text(), "mine")

    def test_interrupted_archive_resumes_without_moving_unrelated_files(self):
        (self.images / "notes").write_text("mine")
        (self.run / "goal.md").write_text("before")
        attempts.prepare_next({"solution_only": True}, self.first, "plan", "after")
        second = self.run / "attempts/2"
        rename = Path.rename

        def interrupt(path, target):
            rename(path, target)
            raise KeyboardInterrupt

        with patch.object(Path, "rename", interrupt), self.assertRaises(KeyboardInterrupt):
            attempts.publish_goal(self.run, second)
        self.assertEqual((self.run / "goal.md").read_text(), "before")
        attempts.publish_goal(self.run, second)
        self.assertEqual((self.images / "notes").read_text(), "mine")
        self.assertEqual((self.first / "published/images/map.svg").read_text(), "original")
        self.assertIn("after", (self.run / "goal.md").read_text())
        new = second / "artifacts/images"
        new.mkdir(parents=True)
        (new / "map.svg").write_text("updated")
        (second / "solution.md").write_text("replacement")
        publication.publish(self.run, second, second)
        self.assertEqual((self.images / "map.svg").read_text(), "updated")
        self.assertEqual((self.images / "notes").read_text(), "mine")

    def test_summary_deduplicates_absolute_and_short_deliverable_paths(self):
        public = self.root / "design.md"
        staged = self.source / "architecture-solutions.md"
        files = {staged: public}
        text = (f"- [Design]({staged})\n"
                f"- [Same design](runs/{self.root.name}/design.md)\n"
                f"- [Second page]({public}#page-2)\n"
                "- [Documentation](https://example.org/design.md)\n")
        cleaned = markdown_links.unique_deliverables(text, files, self.root)
        self.assertNotIn("Same design", cleaned)
        self.assertIn("Second page", cleaned)
        self.assertIn("Documentation", cleaned)
        short_only = f"- [Design](runs/{self.root.name}/design.md)"
        rendered = markdown_links.render(short_only, files, root=self.root, output=self.root)
        self.assertEqual(rendered, "- [Design](design.md)")

    def test_summary_removes_absolute_path_from_link_label(self):
        solution = self.root / "solution.md"
        for label in (str(solution), f"Final solution ({solution})", f"Final solution: {solution}"):
            with self.subTest(label=label):
                text = f"- [{label}](runs/{self.root.name}/solution.md)"
                cleaned = markdown_links.unique_deliverables(text, {}, self.root)
                self.assertEqual(cleaned, f"- [Final solution](runs/{self.root.name}/solution.md)")

    def test_link_mapping_only_matches_complete_path_components(self):
        text = "[Log](/run/staging/log) [Image](/run/sta/map.svg) [Other](/run/sta.svg)"
        links = {Path("/run/sta"): Path("/snapshot")}
        self.assertEqual(markdown_links.render(text, links),
                         "[Log](/run/staging/log) [Image](/snapshot/map.svg) [Other](/run/sta.svg)")

    def test_layout_round_trip(self):
        layout = RunLayout.for_run(self.root, "example")
        self.assertEqual(RunLayout.from_attempt(layout.attempt(3)), layout)
        self.assertEqual(layout.state_dir, self.root.resolve())
        self.assertEqual(layout.run_id, "example")
        self.assertEqual(layout.terminal(str(layout.summary)), "runs/example/summary.md")

    def test_history_keeps_original_links_after_replacement(self):
        sections = dict.fromkeys(prompts.SUMMARY_FIELDS, "fixture")
        sections["Deliverables"] = f"[Map]({self.images / 'map.svg'}) [Answer]({self.root / 'solution.md'})"
        workflow.publish_summary(self.run, "complete", 1, "COMPLETE", sections)
        workflow.summarize(self.run, {"solution_only": True}, self.root, "complete", 1, "")
        self.assertIn("[Map](images/map.svg)", (self.root / "summary.md").read_text())
        (self.run / "goal.md").write_text("design")
        attempts.prepare_next({"solution_only": True}, self.first, "plan", "revise")
        attempts.publish_goal(self.run, self.run / "attempts/2")
        self.images.mkdir(exist_ok=True)
        (self.images / "map.svg").write_text("replacement")
        (self.root / "solution.md").write_text("new answer")
        history = (self.first / "summary.md").read_text()
        for label, expected in [("Map", "original"), ("Answer", "reviewed")]:
            link = history.split(f"[{label}](")[1].split(")")[0]
            self.assertEqual((self.first / link).read_text(), expected)

    def test_encoded_and_relative_links_survive_follow_up(self):
        from urllib.parse import quote, unquote, urlsplit
        second = self.run / "attempts/2"
        original = second / "artifacts/network design (1)#%.svg"
        original.parent.mkdir(parents=True)
        original.write_text("first version")
        # Use a separate completed attempt with a new set of outputs.
        (self.run / "goal.md").write_text("design")
        (second / "goal.md.pending").write_text("new design")
        attempts.publish_goal(self.run, second)
        (second / "solution.md").write_text("reviewed")
        (second / "routing.json").write_text('{"outcome":"PASS","route_request":"PASS"}')
        publication.publish(self.run, second, second)
        public = self.root / original.name
        for label, url in (("absolute", quote(str(public))), ("relative", quote(public.name)),
                           ("staged", quote(str(original)))):
            with self.subTest(label=label):
                sections = dict.fromkeys(prompts.SUMMARY_FIELDS, "fixture")
                sections["Deliverables"] = f'[Map]({url}?view=1#page "preview")'
                workflow.publish_summary(self.run, "complete", 2, "COMPLETE", sections)
                workflow.summarize(self.run, {"solution_only": True}, self.root, "complete", 2, "")
                for md, expected in ((self.root / "summary.md", public), (second / "summary.md", original)):
                    link = md.read_text().split("[Map](")[1].split(' "preview")')[0]
                    self.assertTrue(link.endswith("?view=1#page"))
                    self.assertTrue((md.parent / unquote(urlsplit(link).path)).samefile(expected))
        attempts.prepare_next({"solution_only": True}, second, "plan", "revise")
        attempts.publish_goal(self.run, self.run / "attempts/3")
        public.write_text("replacement")
        self.assertEqual((second / unquote(urlsplit(link).path)).read_text(), "first version")

    def test_relative_summary_link_and_unrelated_markdown(self):
        sections = dict.fromkeys(prompts.SUMMARY_FIELDS, "fixture")
        untouched = f"Text {self.images}/map.svg [external](https://example.org{self.images}/map.svg) [local](#top)"
        sections["Deliverables"] = f"![Map](images/map.svg) {untouched}"
        workflow.publish_summary(self.run, "complete", 1, "COMPLETE", sections)
        workflow.summarize(self.run, {"solution_only": True}, self.root, "complete", 1, "")
        for md in (self.first / "summary.md", self.root / "summary.md"):
            self.assertIn(untouched, md.read_text())
        link = (self.first / "summary.md").read_text().split("![Map](")[1].split(")")[0]
        self.assertTrue((self.first / link).samefile(self.source / "images/map.svg"))

    def test_destination_syntax_and_terminal_links(self):
        from contextlib import redirect_stdout
        from io import StringIO

        text = ('[map]: <images/map.svg#view> "caption"\n'
                '[example](https://example.org/a(b)) `[code](images/map.svg)`\n'
                '~~~\n[skip](images/map.svg)\n~~~\n')
        history = markdown_links.render(text, {}, root=self.root, output=self.first,
                                       historical={self.images: self.source / "images"})
        self.assertEqual(history, text.replace('images/map.svg#view', 'artifacts/images/map.svg#view'))
        sections = dict.fromkeys(prompts.SUMMARY_FIELDS, "fixture")
        url = f"https://example.org{self.images}/map.svg"
        sections["Deliverables"] = f"[external]({url})"
        workflow.publish_summary(self.run, "complete", 1, "COMPLETE", sections)
        with redirect_stdout(StringIO()) as stream:
            workflow.summarize(self.run, {"solution_only": True}, self.root, "complete", 1, "")
        self.assertIn(url, stream.getvalue())

    def test_render_preserves_code_and_incomplete_markup(self):
        link = "[sample](images/map.svg)"
        tick = chr(96)
        examples = [
            "    " + link, "\t" + link,
            "  ~~~md\n  " + link + "\n  ~~~~",
            "   " + tick * 3 + "md\n" + link + "\n   " + tick * 3,
            tick * 2 + "literal " + tick + " " + link + tick * 2,
            tick + "first line\n" + link + tick,
            "\\" + link, "literal ](images/map.svg)", "[sample](images/map.svg",
            "[sample](<images/map.svg>", "[sample](images/map.svg " + '"unclosed',
        ]
        for example in examples:
            with self.subTest(example=example):
                actual = markdown_links.render(example + "\n\n" + link, {}, root=self.root,
                                               output=self.root / "history")
                self.assertEqual(actual, example + "\n\n[sample](../images/map.svg)")
