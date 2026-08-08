import base64
import concurrent.futures
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import y_py

import server


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.shared = self.root / "shared_files"
        self.shared.mkdir()
        self.collab = self.root / "collab"
        self.revisions = self.root / "revisions"
        self.patches = [
            mock.patch.object(server, "SHARED_DIR", self.shared),
            mock.patch.object(server, "COLLAB_STATE_DIR", self.collab),
            mock.patch.object(server, "REVISION_DIR", self.revisions),
        ]
        for patcher in self.patches:
            patcher.start()
        server.editor_sessions.clear()

    def tearDown(self):
        server.editor_sessions.clear()
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp_dir.cleanup()

    def test_two_concurrent_yjs_updates_are_merged_and_persisted(self):
        path = self.shared / "paper.tex"
        path.write_text("abc", encoding="utf-8")
        room = server._ensure_session("paper.tex")
        initial = room["state"]

        client_a = y_py.YDoc()
        client_b = y_py.YDoc()
        y_py.apply_update(client_a, initial)
        y_py.apply_update(client_b, initial)
        vector = y_py.encode_state_vector(client_a)

        with client_a.begin_transaction() as txn:
            client_a.get_text("content").insert(txn, 1, "A")
        with client_b.begin_transaction() as txn:
            client_b.get_text("content").insert(txn, 2, "B")

        update_a = y_py.encode_state_as_update(client_a, vector)
        update_b = y_py.encode_state_as_update(client_b, vector)
        server._apply_collab_update("paper.tex", update_a, "alice")
        server._apply_collab_update("paper.tex", update_b, "bob")

        content = path.read_text(encoding="utf-8")
        self.assertEqual(5, len(content))
        self.assertIn("A", content)
        self.assertIn("B", content)

        server.editor_sessions.clear()
        reloaded = server._ensure_session("paper.tex")
        self.assertEqual(content, server._content_from_state(reloaded["state"]))

    def test_three_sse_clients_can_open_same_room_from_different_threads(self):
        path = self.shared / "paper.tex"
        path.write_text("BASE", encoding="utf-8")
        server._ensure_session("paper.tex")
        token = server.make_auth_token("member")

        def open_stream(index):
            client = server.app.test_client()
            client.set_cookie("auth_token", token)
            client.set_cookie("nickname", f"member-{index}")
            response = client.get(
                f"/api/editor/stream?file=paper.tex&sid=sid-{index}",
                buffered=False,
            )
            try:
                first_event = next(response.response).decode("utf-8")
                return response.status_code, first_event
            finally:
                response.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(open_stream, range(3)))

        self.assertTrue(all(status == 200 for status, _ in results))
        self.assertTrue(all(event.startswith("event: init") for _, event in results))

    def test_concurrent_entry_snapshots_are_deduplicated(self):
        path = self.shared / "paper.tex"
        path.write_text("BASE", encoding="utf-8")
        server._ensure_session("paper.tex")

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            revision_ids = list(pool.map(
                lambda index: server._create_revision("paper.tex", f"member-{index}", "进入编辑器时版本"),
                range(3),
            ))

        self.assertEqual(1, len(set(revision_ids)))
        self.assertEqual(1, len(server._list_revisions("paper.tex")))

    def test_external_file_change_replaces_saved_collab_state_once(self):
        path = self.shared / "paper.tex"
        path.write_text("old", encoding="utf-8")
        server._ensure_session("paper.tex")
        server.editor_sessions.clear()

        path.write_text("external", encoding="utf-8")
        room = server._ensure_session("paper.tex")
        self.assertEqual("external", server._content_from_state(room["state"]))

        server.editor_sessions.clear()
        room = server._ensure_session("paper.tex")
        self.assertEqual("external", server._content_from_state(room["state"]))

    def test_revision_restore_is_broadcast_as_a_valid_yjs_update(self):
        path = self.shared / "paper.tex"
        path.write_text("initial", encoding="utf-8")
        room = server._ensure_session("paper.tex")
        remote = y_py.YDoc()
        y_py.apply_update(remote, room["state"])

        initial_revision = server._create_revision("paper.tex", "alice", "baseline")
        _, changed_update = server._replace_collab_content("paper.tex", "changed")
        y_py.apply_update(remote, changed_update)
        self.assertEqual("changed", str(remote.get_text("content")))
        server._create_revision("paper.tex", "bob", "changed")

        content = server._load_revision_content("paper.tex", initial_revision)
        _, restore_update = server._replace_collab_content("paper.tex", content)
        y_py.apply_update(remote, restore_update)

        self.assertEqual("initial", str(remote.get_text("content")))
        self.assertEqual("initial", path.read_text(encoding="utf-8"))
        self.assertEqual(2, len(server._list_revisions("paper.tex")))

    def test_history_api_lists_and_restores_a_revision(self):
        path = self.shared / "paper.tex"
        path.write_text("baseline", encoding="utf-8")
        server._ensure_session("paper.tex")
        revision_id = server._create_revision("paper.tex", "alice", "baseline")
        server._replace_collab_content("paper.tex", "newer")

        client = server.app.test_client()
        client.set_cookie("auth_token", server.make_auth_token("member"))
        history = client.get("/api/editor/history?file=paper.tex")
        self.assertEqual(200, history.status_code)
        self.assertEqual(revision_id, history.get_json()["revisions"][0]["id"])

        with mock.patch.object(server, "state") as fake_state, mock.patch.object(server, "_schedule_compile"):
            restored = client.post("/api/editor/restore", json={"file": "paper.tex", "revision_id": revision_id})
        self.assertEqual(200, restored.status_code)
        self.assertTrue(restored.get_json()["ok"])
        self.assertEqual("baseline", path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(server._list_revisions("paper.tex")), 2)
        fake_state.add_event.assert_called_once()


class ImportTests(unittest.TestCase):
    def test_unchanged_watched_file_does_not_sleep_or_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "q1.tex"
            source.write_text("content", encoding="utf-8")
            os.utime(source, (1, 1))
            stat = source.stat()
            fake_state = mock.Mock()
            fake_state.watch_dirs = [str(root)]
            fake_state.file_meta = {
                "stored.tex": {
                    "watched_from": str(source),
                    "source_mtime": stat.st_mtime,
                    "source_size": stat.st_size,
                }
            }
            with mock.patch.object(server, "state", fake_state), \
                 mock.patch.object(server, "compute_sha256") as sha:
                imported = server.import_from_watch_dirs()
            self.assertEqual([], imported)
            sha.assert_not_called()


class LatexWorkspaceTests(unittest.TestCase):
    def test_force_compile_broadcasts_queued_before_starting_worker(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            (shared / "paper.tex").write_text("content", encoding="utf-8")
            client = server.app.test_client()
            client.set_cookie("auth_token", server.make_auth_token("member"))
            client.set_cookie("nickname", "alice")
            order = []
            room = {"revision": 7}

            with mock.patch.object(server, "SHARED_DIR", shared), \
                 mock.patch.object(server, "_ensure_session", return_value=room), \
                 mock.patch.object(server, "_create_revision"), \
                 mock.patch.object(server, "_broadcast_all", side_effect=lambda *args: order.append("queued")), \
                 mock.patch.object(server, "_schedule_compile", side_effect=lambda *args, **kwargs: order.append("scheduled")):
                response = client.post(
                    "/api/editor/update",
                    json={"file": "paper.tex", "sid": "test", "type": "force_compile"},
                )

            self.assertEqual(200, response.status_code)
            self.assertEqual(["queued", "scheduled"], order)

    def test_nested_latex_entry_uses_posix_path_and_project_search_dirs(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            nested = work / "template"
            nested.mkdir()
            entry = nested / "example.tex"
            entry.write_text(r"\documentclass{custom}", encoding="utf-8")

            argument, environment = server._latex_compile_context(work, entry)

            self.assertEqual("template/example.tex", argument)
            search_dirs = environment["TEXINPUTS"].split(os.pathsep)
            self.assertIn(".", search_dirs)
            self.assertIn("template", search_dirs)

    def test_missing_body_resources_become_visible_placeholders(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            nested = work / "template"
            nested.mkdir()
            entry = nested / "example.tex"
            (nested / "existing.png").write_bytes(b"png")
            entry.write_text(
                "\\documentclass{article}\n"
                "\\input{missing-preamble}\n"
                "\\begin{document}\n"
                "\\includegraphics{existing.png}\n"
                "\\includegraphics[width=.6\\textwidth]{missing-image}\n"
                "\\input{missing-section}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )

            missing = server._patch_missing_latex_resources(entry, work)
            patched = entry.read_text(encoding="utf-8")

            self.assertIn(r"\input{missing-preamble}", patched)
            self.assertIn(r"\includegraphics{existing.png}", patched)
            self.assertNotIn(r"\includegraphics[width=.6\textwidth]{missing-image}", patched)
            self.assertNotIn(r"\input{missing-section}", patched)
            self.assertIn("Missing image", patched)
            self.assertIn("Missing file", patched)
            self.assertEqual(
                {("image", "missing-image"), ("file", "missing-section")},
                set(missing),
            )

    def test_latex_error_reports_missing_dependency_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tex = root / "q2.tex"
            cache = root / "cache"
            cache.mkdir()
            tex.write_text("content", encoding="utf-8")
            (cache / "fixed.log").write_text(
                "! LaTeX Error: File `tables/q2_core_tables.tex' not found.\n"
                "! Emergency stop.\n"
                "! LaTeX Error: File `tables/q2_core_tables.tex' not found.\n",
                encoding="utf-8",
            )
            with mock.patch.object(server, "LATEX_CACHE_DIR", cache), \
                 mock.patch.object(server, "_latex_cache_key", return_value="fixed"):
                error = server.get_latex_error(tex)

            self.assertEqual(
                "缺少引用文件：tables/q2_core_tables.tex。请将该文件上传到共享平台或移除对应引用。",
                error,
            )

    def test_latex_error_includes_undefined_command_line(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tex = root / "q2.tex"
            cache = root / "cache"
            cache.mkdir()
            tex.write_text("content", encoding="utf-8")
            (cache / "fixed.log").write_text(
                "! Undefined control sequence.\n"
                "l.22   \\bm\n"
                "! Undefined control sequence.\n"
                "l.22   \\bm\n",
                encoding="utf-8",
            )
            with mock.patch.object(server, "LATEX_CACHE_DIR", cache), \
                 mock.patch.object(server, "_latex_cache_key", return_value="fixed"):
                error = server.get_latex_error(tex)

            self.assertEqual("未定义控制命令（第 22 行：\\bm）", error)

    def test_async_compile_error_status_keeps_specific_message(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shared = root / "shared"
            shared.mkdir()
            collab = root / "collab"
            revisions = root / "revisions"
            (shared / "paper.tex").write_text("content", encoding="utf-8")
            server.editor_sessions.clear()
            try:
                with mock.patch.object(server, "SHARED_DIR", shared), \
                     mock.patch.object(server, "COLLAB_STATE_DIR", collab), \
                     mock.patch.object(server, "REVISION_DIR", revisions), \
                     mock.patch.object(server, "compile_latex", return_value=None), \
                     mock.patch.object(server, "get_latex_error", return_value="Undefined control sequence: \\bm"), \
                     mock.patch.object(server, "_broadcast_all") as broadcast:
                    room = server._ensure_session("paper.tex")
                    room["compile_generation"] = 1
                    server._compile_latex_async("paper.tex", 1)

                error_statuses = [
                    call.args[2] for call in broadcast.call_args_list
                    if call.args[1] == "compile_status" and call.args[2].get("status") == "error"
                ]
                self.assertEqual("Undefined control sequence: \\bm", error_statuses[-1]["error"])
            finally:
                server.editor_sessions.clear()

    def test_snippet_wrapper_loads_bm_package(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shared = root / "shared"
            work = root / "work"
            shared.mkdir()
            work.mkdir()
            snippet = shared / "q2.tex"
            content = r"\begin{equation}\bm e_i\end{equation}"
            snippet.write_text(content, encoding="utf-8")
            fake_state = mock.Mock()
            fake_state.file_meta = {}
            fake_state.watch_dirs = []
            with mock.patch.object(server, "SHARED_DIR", shared), mock.patch.object(server, "state", fake_state):
                wrapped = server._prepare_latex_workspace(snippet, work, True, content)

            wrapped_text = wrapped.read_text(encoding="utf-8")
            self.assertIn(r"\usepackage{bm}", wrapped_text)

    def test_cache_key_changes_when_a_dependency_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.tex"
            section = root / "q1.tex"
            main.write_text(r"\input{q1}", encoding="utf-8")
            section.write_text("first", encoding="utf-8")
            fake_state = mock.Mock()
            fake_state.file_meta = {}
            fake_state.watch_dirs = []
            with mock.patch.object(server, "SHARED_DIR", root), mock.patch.object(server, "state", fake_state):
                first = server._latex_cache_key(main, False)
                section.write_text("second", encoding="utf-8")
                second = server._latex_cache_key(main, False)
            self.assertNotEqual(first, second)

    def test_watched_section_keeps_its_logical_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            paper = Path(temp) / "paper"
            sections = paper / "sections"
            sections.mkdir(parents=True)
            source = sections / "q1.tex"
            source.write_text("content", encoding="utf-8")
            meta = {"watched_from": str(source), "original_name": "q1.tex"}
            fake_state = mock.Mock()
            fake_state.watch_dirs = [str(sections)]
            with mock.patch.object(server, "state", fake_state):
                logical = server._logical_path_for("stored_q1.tex", meta)
            self.assertEqual("sections/q1.tex", logical)


class SharingTests(unittest.TestCase):
    def test_markdown_preview_escapes_html_and_rejects_script_links(self):
        rendered = server.render_markdown(
            '# <img src=x onerror="alert(1)">\n'
            '[bad](javascript:alert(1))\n'
            '[good](https://example.com)'
        )

        self.assertNotIn("<img", rendered)
        self.assertIn("&lt;img", rendered)
        self.assertNotIn('href="javascript:', rendered)
        self.assertIn('href="https://example.com"', rendered)

    def test_latex_fallback_preview_escapes_raw_html(self):
        rendered = server.render_latex_preview(
            r"\begin{document}<script>alert(1)</script>\section{Safe}\end{document}"
        )

        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)

    def test_scan_includes_download_only_files_and_marks_latest_version(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            old = shared / "old.docx"
            latest = shared / "latest.docx"
            old.write_bytes(b"old")
            latest.write_bytes(b"latest")
            fake_state = mock.Mock()
            fake_state.watch_dirs = []
            fake_state.get_file_meta.side_effect = lambda name: {
                "old.docx": {
                    "original_name": "report.docx", "logical_path": "docs/report.docx",
                    "uploaded_at": "2026-07-01T10:00:00", "uploaded_by": "alice",
                },
                "latest.docx": {
                    "original_name": "report.docx", "logical_path": "docs/report.docx",
                    "uploaded_at": "2026-07-02T10:00:00", "uploaded_by": "bob",
                },
            }[name]
            with mock.patch.object(server, "SHARED_DIR", shared), mock.patch.object(server, "state", fake_state):
                files = server.scan_files()

            self.assertEqual(2, len(files))
            by_name = {item["stored_name"]: item for item in files}
            self.assertEqual("DOCX", by_name["latest.docx"]["type"])
            self.assertEqual(2, by_name["latest.docx"]["version_count"])
            self.assertTrue(by_name["latest.docx"]["is_latest"])
            self.assertFalse(by_name["old.docx"]["is_latest"])

    def test_multiple_upload_preserves_relative_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp)
            fake_state = mock.Mock()
            client = server.app.test_client()
            client.set_cookie("auth_token", server.make_auth_token("member"))
            client.set_cookie("nickname", "alice")
            payload = {
                "question": "A",
                "file": [
                    (io.BytesIO(b"one"), "sections/q1.tex"),
                    (io.BytesIO(b"two"), "tables/result.tex"),
                ],
            }
            with mock.patch.object(server, "SHARED_DIR", shared), mock.patch.object(server, "state", fake_state):
                response = client.post("/upload", data=payload, content_type="multipart/form-data")

            self.assertEqual(302, response.status_code)
            self.assertEqual(2, fake_state.set_file_meta.call_count)
            logical_paths = {call.args[1]["logical_path"] for call in fake_state.set_file_meta.call_args_list}
            self.assertEqual({"sections/q1.tex", "tables/result.tex"}, logical_paths)
            self.assertEqual(2, len(list(shared.iterdir())))


if __name__ == "__main__":
    unittest.main()
