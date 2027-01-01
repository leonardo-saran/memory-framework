"""Verify the local transcript, attachment and retry contracts."""

import contextlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from test_capture import Sandbox
from test_memory import _run_git
from vestigia import attachments as media, blocks, outbox, transcript as tr
from vestigia.io_utils import write_json_file


class Payloads(Sandbox):
    def test_supported_messages(self):
        self.assertEqual(tr.flatten_content({"content": ["one", {"content": "two"}, 1]}), "one\ntwo")
        self.assertEqual(tr.flatten_content({"text": "value"}), "value")
        self.assertEqual(tr.extract_hook_cwd({"workspaceRoots": [None, "abc"]}), "abc")
        self.assertEqual(tr.extract_hook_cwd({}), os.getcwd())
        with patch.object(os, "getcwd", side_effect=OSError):
            self.assertEqual(tr.extract_hook_cwd({}), "")
        self.assertEqual(tr.extract_user_prompt_from_payload({"userPromptSubmit": {"prompt": "Q"}}), "Q")
        extract = tr.extract_messages_from_transcript_obj
        for invalid in [
            None,
            {},
            dict(type="PLANNER_RESPONSE", status="START"),
            dict(type="response_item", payload={"phase": "commentary"}),
            dict(type="response_item", payload={}),
            dict(
                type="event_msg",
                payload=dict(type="item_completed", item=dict(type="agent_message", phase="commentary")),
            ),
        ]:
            self.assertEqual(extract(invalid), [])
        for obj in [
            dict(PLANNER_RESPONSE=dict(content="ok")),
            dict(type="event_msg", payload=dict(type="task_complete", last_agent_message="ok")),
            dict(type="assistant", text="ok"),
        ]:
            self.assertEqual(extract(obj), [("assistant", "ok")])
        for role in ["assistant", "user"]:
            for obj in [
                dict(
                    type="event_msg",
                    payload=dict(type="item_completed", item=dict(type=role + "_message", text="ok")),
                ),
                dict(type="response_item", payload=dict(type="message", role=role, text="ok")),
                dict(message=dict(role=role, content="ok")),
            ]:
                self.assertEqual(extract(obj), [(role, "ok")])
                self.assertEqual(media._classify_transcript_obj_for_media(obj)[0], role)
        for kind in ["event_msg", "response_item", "unknown"]:
            self.assertEqual(
                media._classify_transcript_obj_for_media(dict(type=kind, payload={}))[0], "other"
            )

    def test_log_tail_and_filtered_evidence(self):
        logs = self.root / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        full = logs / "transcript_full.jsonl"
        short = logs / "transcript.jsonl"
        full.touch()
        short.touch()
        payload = dict(transcriptPath=str(short))
        self.assertEqual(tr.resolve_transcript_file(dict(artifactDirectoryPath=str(self.root))), full)
        self.assertEqual(tr.resolve_transcript_file(payload), full)
        self.assertEqual(tr._recent_records(payload), [])
        self.assertEqual(media.extract_latest_user_images_from_transcript(payload), [])
        with patch("builtins.open", side_effect=OSError):
            self.assertFalse(tr._recent_records(payload))
            self.assertFalse(media.extract_latest_user_images_from_transcript(payload))
        records = [
            dict(role="user", content="question"),
            dict(payload=dict(type="exec_command_end", command="memory meta", exit_code=0)),
            dict(payload=dict(type="patch_apply_end", success=True, changes=dict(a=1))),
            dict(
                message=dict(
                    role="assistant",
                    content=[
                        dict(type="tool_use", name="Read", id="1"),
                        dict(type="tool_use", name="Bash", input="memory meta", id="2"),
                    ],
                )
            ),
            dict(message=dict(content=[None, dict(type="tool_result", tool_use_id="1", is_error=True)])),
        ]
        full.write_bytes(("\n".join(map(json.dumps, records)) + "\nbad").encode())
        evidence = tr.tool_evidence(payload, "question")
        self.assertIn("Read error", evidence)
        self.assertIn("patch 1 paths", evidence)
        self.assertNotIn("command", evidence)
        rows = [
            dict(role="user", content="old"),
            dict(role="user", content=["", dict(filePath="pic"), dict(text="new")]),
            {},
        ]
        full.write_bytes(json.dumps({"messages": rows}).encode())
        self.assertEqual(media.extract_latest_user_images_from_transcript(payload), [dict(filePath="pic")])
        with full.open("wb") as f:
            f.seek(29 * 1024 * 1024)
            f.write(("\nbad\n" + "\n".join(map(json.dumps, rows))).encode())
        self.assertEqual(tr._recent_records(payload), rows)
        self.assertEqual(media.extract_latest_user_images_from_transcript(payload), [dict(filePath="pic")])

    def test_media_formats(self):
        decode = media._decode_attachment_item
        mime = "image/png"
        uri = "data:image/png;base64,YQ=="
        self.assertEqual(media._sanitize_attachment_filename("pic", "png"), "pic.png")
        self.assertEqual(
            media.extract_attachments_from_payload(dict(userInput=dict(images=[uri]))), [dict(uri=uri)]
        )
        for item in [dict(image_url=uri), dict(image_url=dict(url=uri))] + [
            {key: "YQ==", "mime": mime} for key in ["data", "inlineData", "data_base64"]
        ]:
            self.assertEqual(decode(item)[0], b"a")
        for item in [
            1,
            {},
            dict(uri="data:bad"),
            dict(uri="data:image/png,abc"),
            dict(uri="data:bad;base64,YQ=="),
            dict(uri="data:image/png;base64,!"),
            dict(data="YQ==", mime="bad"),
            dict(data="!", mime=mime),
            dict(filePath=str(self.root / "missing")),
        ]:
            self.assertIsNone(decode(item), item)
        self.assertIsNone(media._decode_base64_payload(""))
        with patch.object(media, "MAX_ATTACHMENT_BYTES", 1):
            self.assertIsNone(media._decode_base64_payload("a" * 2048))
        local = self.root / "x.png"
        local.touch()
        item = dict(file_path=str(local))
        self.assertIsNone(decode(item))
        local.write_bytes(b"ok")
        self.assertEqual(decode(item)[0], b"ok")
        if os.name != "nt":
            self.assertEqual(decode(dict(uri=str(local)))[0], b"ok")
        for method in ["stat", "read_bytes"]:
            with patch.object(Path, method, side_effect=OSError):
                self.assertIsNone(decode(item))
        with patch.object(Path, "read_bytes", return_value=b""):
            self.assertIsNone(decode(item))

    def test_manifest_repair_and_lock_failure(self):
        att = self.root / "attachments"
        item = dict(data="YQ==", mime="image/png")
        ingest = media.ingest_attachments
        link = media.link_attachments_to_block
        with patch.dict(os.environ, MEMORY_ATTACHMENTS_REPO=str(att)):
            self.assertFalse(ingest(self.repo, []))
            self.assertFalse(ingest(self.repo, [item]))
            self.assertFalse(link(self.repo, [], "topic"))
            self.assertFalse(link(self.repo, ["x"], "topic"))
            _run_git(self.root, ["init", "-b", "edge", str(att)])
            _run_git(att, ["commit", "--allow-empty", "-m", "init"])
            self.assertFalse(ingest(self.repo, [{}]))
            with patch.object(media, "RepoSyncLock", return_value=contextlib.nullcontext(False)):
                self.assertFalse(ingest(self.repo, [item]))
                self.assertFalse(link(self.repo, ["x"], "topic"))
            self.assertFalse(link(self.repo, ["x"], "topic"))
            (rel,) = ingest(self.repo, [item])
            self.assertEqual(ingest(self.repo, [item, item]), [rel])
            manifest = att / "manifest.json"
            data = json.loads(manifest.read_text(encoding="utf8"))
            (att / rel).unlink()
            entry = data["assets"][0]
            entry["path"] = "../outside"
            write_json_file(manifest, data)
            with self.assertRaises(ValueError):
                ingest(self.repo, [item])
            self.assertFalse((self.root / "outside").exists())
            entry["path"] = ""
            write_json_file(manifest, data)
            self.assertEqual(ingest(self.repo, [item], "source"), [rel])
            self.assertEqual((att / rel).read_bytes(), b"a")
            self.assertEqual(json.loads(manifest.read_bytes())["assets"][0]["sources"], ["source"])

    def test_link_retry_does_not_duplicate_turn(self):
        state = dict(session_id="s", agent="pi", cwd=str(self.root))
        chunks = [blocks.format_turn_block(r, "text", "202501010000", []) for r in ["User", "Assistant"]]
        outbox.enqueue(
            self.repo,
            state,
            dict(user="u", answer="a", attachments=["attachment"], chunks=chunks, evidence="", hash="h"),
        )
        with patch.object(media, "link_attachments_to_block", side_effect=[False, True]):
            self.assertEqual(outbox.drain(self.repo), 0)
            self.assertEqual(outbox.stats(self.repo), (1, 1))
            self.assertEqual(outbox.drain(self.repo, force=True), 1)
        (row,) = blocks.iter_block_files(self.repo)
        self.assertEqual(blocks.load_block(*row)["turns"], 1)

    def test_malformed_records_and_duplicate_media(self):
        self.assertFalse(tr.flatten_content({}))
        self.assertEqual(tr.extract_hook_cwd(dict(workspacePaths=[], workspaceRoots=["path"])), "path")
        self.assertIsNone(media._decode_base64_payload("a"))
        for obj in [dict(source={"type": "base64"}), dict(inlineData={})]:
            self.assertIsNone(media._decode_attachment_item(obj))
        self.assertFalse(media.extract_attachments_from_payload(dict(files=["file", None])))
        for obj in [
            dict(type="event_msg", payload=dict(type="item_completed", item={"type": "unknown"})),
            dict(type="response_item", payload={"type": "message", "role": "tool"}),
            dict(message=dict(role="tool")),
        ]:
            self.assertFalse(tr.extract_messages_from_transcript_obj(obj))
            self.assertEqual(media._classify_transcript_obj_for_media(obj)[0], "other")
        file = self.root / "transcript.jsonl"
        payload = dict(transcriptPath=str(file))
        file.write_bytes(b"42")
        self.assertEqual(tr._recent_records(payload), [])
        self.assertEqual(media.extract_latest_user_images_from_transcript(payload), [])
        event = dict(type="USER_INPUT", images=["pic", "pic"], text="hi")
        file.write_bytes(("42\n\n" + json.dumps(event) + "\n" + json.dumps(event)).encode())
        self.assertEqual(tr._recent_records(payload), [event, event])
        self.assertEqual(media.extract_latest_user_images_from_transcript(payload), [{"uri": "pic"}])
        with patch.object(
            tr,
            "_recent_records",
            return_value=[
                dict(role="user", content="x"),
                dict(payload=dict(type="patch_apply_end", success=True, changes=None)),
                dict(message=dict(content=[dict(type="tool_use", name="Read", id="not-returned")])),
            ],
        ):
            self.assertEqual(tr.tool_evidence({}, "x"), "")

    def test_single_json_media_and_existing_asset(self):
        source = self.root / "log"
        source.write_bytes(json.dumps(dict(type="USER_INPUT", images=["pic"])).encode())
        self.assertEqual(
            media.extract_latest_user_images_from_transcript(dict(transcriptPath=str(source))),
            [dict(uri="pic")],
        )
        with patch.object(media, "default_attachments_repo", return_value=self.repo):
            item = dict(data="YQ==", mime="image/png")
            (rel,) = media.ingest_attachments(self.repo, [item])
            (self.repo / "manifest.json").unlink()
            self.assertEqual(media.ingest_attachments(self.repo, [item]), [rel])

    def test_review_while_attachment_offline(self):
        from test_memory import _run_cli

        for operation in ("review", "forget"):
            state = dict(session_id=operation, agent="pi", cwd=str(self.root))
            chunks = [
                blocks.format_turn_block(r, "text", "202501010000", ["pic"]) for r in ("User", "Assistant")
            ]
            outbox.enqueue(
                self.repo,
                state,
                dict(user="text", answer="text", attachments=["pic"], chunks=chunks, evidence="", hash="h"),
            )
            with patch.object(media, "link_attachments_to_block", return_value=False):
                outbox.drain(self.repo)
                self.assertEqual(outbox.link_count(self.repo), 1)
                try:
                    outbox.barrier(self.repo)
                except outbox.PendingCaptureError:
                    self.fail("attachment retry blocked session control")
            rel = blocks.iter_block_files(self.repo)[-1][0]
            if operation == "review":
                cmd = ["meta", "--repo", str(self.repo), "--file", rel]
                token = json.loads(_run_cli(cmd + ["--inspect"]).stdout)["token"]
                result = _run_cli(
                    cmd
                    + [
                        "--accept",
                        token,
                        "--subject",
                        "new",
                        "--summary",
                        "verified",
                        "--tags",
                        "db",
                        "--links",
                        "",
                        "--handoff",
                        "done",
                    ]
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    _run_cli(["mute", "--repo", str(self.repo), "--session", operation]).returncode, 0
                )
            else:
                blocks.strip_last_turns(self.repo, rel, 1)
            before = (self.repo / rel).read_bytes() if operation == "review" else None
            with patch.object(media, "link_attachments_to_block", return_value=True) as link:
                outbox.drain(self.repo, force=True)
                self.assertEqual(link.called, operation == "review")
            self.assertEqual(outbox.stats(self.repo), (0, 0))
            if before:
                self.assertEqual((self.repo / rel).read_bytes(), before)
            else:
                self.assertFalse((self.repo / rel).exists())

    def test_legacy_pending_after_metadata_edit(self):
        rel = self.block()
        text = (self.repo / rel).read_text(encoding="utf8")
        chunks = blocks.complete_turns(blocks.split_body(text)[2])
        state = dict(session_id="legacy", agent="pi", cwd=str(self.root))
        outbox.enqueue(
            self.repo,
            state,
            dict(
                user="question", answer="answer", attachments=["pic"], chunks=chunks, evidence="", hash="h"
            ),
        )
        with contextlib.closing(outbox.connect(self.repo)) as db, db:
            db.execute("UPDATE events SET target=?, expected='old'", (rel,))
        with patch.object(media, "link_attachments_to_block", return_value=True):
            self.assertEqual(outbox.drain(self.repo), 1)
        self.assertEqual((self.repo / rel).read_text(encoding="utf8"), text)
