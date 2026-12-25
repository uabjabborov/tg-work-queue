import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram.error import TimedOut

from database import Database, SyncTarget
from presentation import MESSAGE_LIMIT, cleanup_message, short_title, visible_length
from review_api import ReviewAPI
from review_sync import review_titles, sync_reviews
from review_urls import parse_review_url
from scheduler import send_reminder

with patch.object(Database, "_init_db"):
    import bot


GROUP = -1001
GITHUB = "https://github.com/team/backend/pull/"
GITLAB = "https://git.example/team/sub/frontend/-/merge_requests/"


def identity(url):
    return parse_review_url(url)[1]


class ReviewAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_tokens_only_access_their_own_github_projects(self):
        requests = {}

        def respond(request):
            requests[request.url.path] = request.headers["Authorization"]
            return httpx.Response(200, json={"state": "open"})

        with patch.dict(os.environ, clear=True, GITHUB_TOKEN_FOR_EXAMPLE_ORG="first",
                        GITHUB_TOKEN_FOR_OTHER_TEAM="second"):
            with self.assertRaisesRegex(ValueError, "TELEGRAM_ALLOWED_GROUP_ID"):
                ReviewAPI.from_environment(None)
            api = ReviewAPI.from_environment(GROUP)
            api.transport = httpx.MockTransport(respond)
            keys = [identity(f"https://github.com/{owner}/app/pull/1")
                    for owner in ("Example-Org", "other-team", "example-org-2", "example_org")]
            await api.fetch_many(keys, timeout=1)
            self.assertEqual(requests, {
                "/repos/Example-Org/app/pulls/1": "Bearer first",
                "/repos/other-team/app/pulls/1": "Bearer second",
            })
            os.environ["GITHUB_TOKEN"] = "default"
            api = ReviewAPI.from_environment(GROUP)
            api.transport = httpx.MockTransport(respond)
            await api.fetch_many(keys[:3], timeout=1)
            self.assertEqual(requests["/repos/Example-Org/app/pulls/1"], "Bearer first")
            self.assertEqual(requests["/repos/example-org-2/app/pulls/1"], "Bearer default")

    def test_configuration_is_optional_independent_and_restricted(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(ReviewAPI.from_environment(None))
            os.environ["GITHUB_TOKEN"] = "secret"
            with self.assertRaisesRegex(ValueError, "TELEGRAM_ALLOWED_GROUP_ID"):
                ReviewAPI.from_environment(None)
            github = ReviewAPI.from_environment(GROUP)
            self.assertIsNotNone(github.endpoint(identity(GITHUB + "1")))
            self.assertIsNone(github.endpoint(identity(GITLAB + "1")))

            del os.environ["GITHUB_TOKEN"]
            os.environ["GITLAB_TOKEN"] = "secret"
            with self.assertRaisesRegex(ValueError, "GITLAB_BASE_URL"):
                ReviewAPI.from_environment(GROUP)
            os.environ["GITLAB_BASE_URL"] = "https://git.example/"
            gitlab = ReviewAPI.from_environment(GROUP)
            self.assertIsNone(gitlab.endpoint(identity(GITHUB + "1")))
            self.assertIsNotNone(gitlab.endpoint(identity(GITLAB + "1")))
            with self.assertRaisesRegex(ValueError, "TELEGRAM_ALLOWED_GROUP_ID"):
                ReviewAPI.from_environment(None)

    def test_invalid_gitlab_configuration_fails_without_disclosing_secrets(self):
        for base in ("http://git.example", "https://user:secret@git.example", "https://git.example?secret",
                     "https://git.example/#secret", "https://git.example:bad", "https://git.example/a/../b",
                     "https://git.example\\@bad.example", "https://[broken"):
            with self.subTest(base=base), self.assertRaises(ValueError) as error:
                ReviewAPI(gitlab_token="secret", gitlab_base_url=base)
            self.assertNotIn("secret", str(error.exception))

    def test_gitlab_http_requires_opt_in_and_a_literal_private_address(self):
        with patch.dict(os.environ, clear=True, GITLAB_TOKEN="test", GITLAB_BASE_URL="http://10.0.0.5"):
            for flag in ("", "false", "typo"):
                os.environ["GITLAB_ALLOW_PRIVATE_HTTP"] = flag
                with self.assertRaisesRegex(ValueError, "GITLAB_BASE_URL"):
                    ReviewAPI.from_environment(GROUP)
            os.environ["GITLAB_ALLOW_PRIVATE_HTTP"] = "true"
            for host in ("git.example", "10.0.0.1.example", "127.0.0.1", "169.254.169.254", "0.0.0.0",
                         "172.32.0.1", "192.169.0.1", "8.8.8.8", "10.0.0.5@10.0.0.6", "10.0.0.5?query",
                         "10.0.0.5#fragment", "10.0.0.5/../test", "10.0.0.5:65536", "010.0.0.1"):
                with self.subTest(host=host), self.assertRaisesRegex(ValueError, "GITLAB_BASE_URL"):
                    os.environ["GITLAB_BASE_URL"] = "http://" + host
                    ReviewAPI.from_environment(GROUP)
            for host in ("10.0.0.5", "172.16.0.1", "172.31.255.1", "192.168.1.1"):
                os.environ["GITLAB_BASE_URL"] = "http://" + host
                api = ReviewAPI.from_environment(GROUP)
                self.assertEqual(api.endpoint((host, "/team/app", "1")),
                                 f"http://{host}/api/v4/projects/team%2Fapp/merge_requests/1")

    async def test_private_http_does_not_follow_redirects_or_change_other_api_destinations(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "http://10.0.0.9/"})

        api = ReviewAPI("gh", "gl", "http://10.0.0.5:8080/lab", httpx.MockTransport(respond),
                        allow_private_http=True)
        mr = "http://10.0.0.5:8080/lab/team/sub/app/-/merge_requests/1?x=2"
        links = [mr, mr.replace("8080", "9090"), mr.replace("0.5", "0.6"), mr.replace("/lab/", "/other/"),
                 GITHUB + "2"]
        with self.assertLogs("review_api", level="WARNING"):
            self.assertEqual(await api.fetch_many([identity(url) for url in links], timeout=1), {})
        self.assertEqual(len(requests), 2)
        lab, hub = sorted(requests, key=lambda request: request.url.host)
        self.assertEqual(str(lab.url), "http://10.0.0.5:8080/lab/api/v4/projects/team%2Fsub%2Fapp/merge_requests/1")
        self.assertEqual(lab.headers["PRIVATE-TOKEN"], "gl")
        self.assertNotIn("Authorization", lab.headers)
        self.assertEqual(hub.url.scheme, "https")
        self.assertNotIn("PRIVATE-TOKEN", hub.headers)
        secure = ReviewAPI(gitlab_token="gl", gitlab_base_url="https://10.0.0.5:8080/lab", allow_private_http=True)
        self.assertTrue(secure.endpoint(identity(mr)).startswith("https://10.0.0.5:8080/"))

    async def test_only_configured_https_endpoints_receive_their_own_token(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

        api = ReviewAPI("gh-secret", "gl-secret", "https://GIT.example:8443/lab/", httpx.MockTransport(respond))
        mr = "http://git.example:8443/lab/team/sub/frontend/-/merge_requests/01?private#discussion"
        pr = "https://GITHUB.COM/team/backend/pull/02/?private#discussion"
        urls = [mr, pr, pr, GITLAB + "2", mr.replace("8443", "8444"), mr.replace("/lab/", "/labs/"),
                mr.replace("git.example", "git.example.other"), mr.replace("team/sub/", ""),
                mr.replace("/team/", "/../"), pr.replace("/team/", "/%2e%2e/"),
                pr.replace("GITHUB.COM", "github.com:9999")]
        with self.assertLogs("review_api", level="WARNING") as logs:
            self.assertEqual(await api.fetch_many(list(map(identity, urls)), timeout=1), {})
        self.assertNotIn("secret", str(logs.output))
        self.assertEqual(len(requests), 2)
        lab, hub = sorted(requests, key=lambda req: req.url.host, reverse=True)
        self.assertEqual(str(lab.url), "https://git.example:8443/lab/api/v4/projects/team%2Fsub%2Ffrontend/merge_requests/1")
        self.assertEqual(str(hub.url), "https://api.github.com/repos/team/backend/pulls/2")
        self.assertEqual(hub.headers["Authorization"], "Bearer gh-secret")
        self.assertNotIn("PRIVATE-TOKEN", hub.headers)
        self.assertEqual(lab.headers["PRIVATE-TOKEN"], "gl-secret")
        self.assertNotIn("Authorization", lab.headers)
        self.assertTrue(all(req.method == "GET" for req in requests))

    async def test_batch_deadline_keeps_fast_lookups(self):
        async def respond(request):
            if request.url.path.endswith("/1"):
                await asyncio.Event().wait()
            return httpx.Response(200, json={"state": "open", "title": "Fast"})

        api = ReviewAPI("token", transport=httpx.MockTransport(respond))
        slow, fast = identity(GITHUB + "1"), identity(GITHUB + "2")
        with self.assertLogs("review_api", level="WARNING"):
            results = await api.fetch_many([slow, fast], timeout=0.1)
        self.assertEqual(list(results), [fast])
        self.assertEqual(results[fast].title, "Fast")


class ReviewSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(str(Path(temp.name) / "queue.db"))
        self.enterContext(patch.object(bot, "db", self.db))
        self.cheer = self.enterContext(patch.object(bot, "schedule_cheer"))
        self.responses = {}
        self.requests = []
        api = ReviewAPI("github", "gitlab", "https://git.example", httpx.MockTransport(self.respond))
        self.send = AsyncMock(return_value=SimpleNamespace(message_id=0))
        self.app = SimpleNamespace(bot_data={"allowed_group_id": GROUP, "review_api": api},
                                   bot=SimpleNamespace(send_message=self.send))
        self.now = datetime.now(timezone.utc)
        self.since = self.now - timedelta(days=14)

    async def respond(self, request):
        self.requests.append(request)
        number = request.url.path.split("/")[-1]
        response = self.responses[number]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, httpx.Response):
            return response
        return httpx.Response(200, json=response)

    async def command(self, text, chat_id=GROUP, username="dave", user_id=1):
        reply = AsyncMock()
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=chat_id, type="supergroup"),
            effective_user=SimpleNamespace(id=user_id, username=username),
            message=SimpleNamespace(text=text, reply_text=reply, is_topic_message=False),
        )
        await bot.handle_message(update, self.app)
        return "\n".join(call.args[0] for call in reply.await_args_list)

    def add(self, url, chat_id=GROUP):
        ref = parse_review_url(url)[0]
        self.db.add_task(chat_id, ref, url, ["@alice"], "@dave", 1)
        return self.db.get_tasks(chat_id)[-1]

    def finish(self, url, outcome="done", days_ago=0):
        task = self.add(url)
        self.db.complete_task(GROUP, task.id, outcome, "@bob", 2, self.now - timedelta(days=days_ago))

    async def test_titles_at_end_of_add_queue_reminder_and_private_lists(self):
        self.responses = {
            "1": {"state": "open", "title": " Fix\n  <bug> &\t test "},
            "2": {"state": "opened", "title": "💡" * 51},
            "3": {"state": "open", "title": "  "},
        }
        url = GITHUB + "1?view=1&tab=2"
        link = f'<a href="{GITHUB}1?view=1&amp;tab=2">backend/1</a>'
        suffix = " — Fix &lt;bug&gt; &amp; test"
        added = await self.command(f"!wadd {url} @alice\n{GITLAB}2 {GITHUB}3")
        self.assertEqual(added.splitlines(), [
            "<b>Added 3</b>", f"{link} → @alice{suffix}",
            f'<a href="{GITLAB}2">frontend/2</a> — ' + "💡" * 49 + "…",
            f'<a href="{GITHUB}3">backend/3</a>',
        ])
        self.assertEqual(short_title("a" * 50), "a" * 50)
        listed = await self.command("!w")
        self.assertIn(f"{link} → @alice (by @dave){suffix}", listed.splitlines())
        self.assertIn("</a> (by @dave) — 💡", listed)
        await send_reminder(GROUP, self.app, Database(self.db.db_path))
        self.assertEqual(self.send.await_args.kwargs["text"], "<b>📋 Reminder: Pending Reviews</b>\n\n" + listed)
        self.send.reset_mock()

        self.assertEqual(await self.command("!wme", username="alice", user_id=3), "")
        self.assertIn(f"{link} → @alice (by @dave){suffix}", self.send.await_args.args[1])
        self.assertEqual(self.send.await_args.kwargs["api_kwargs"]["ephemeral_message_parameters"]["receiver_user_id"], 3)
        await self.command("!wdone 1", username="bob", user_id=2)
        await self.command("!wbounce 2", username="bob", user_id=2)
        self.assertEqual(self.cheer.call_count, 2)
        self.assertEqual(await self.command("!wme"), "")
        private = self.send.await_args.args[1]
        self.assertRegex(private, r"backend/1</a> — approved by @bob on \w+ \d+ — Fix &lt;bug&gt; &amp; test")
        self.assertRegex(private, r"frontend/2</a> — bounced by @bob on \w+ \d+ — 💡")
        readded = await self.command(f"!wadd {GITLAB}02?new @bob")
        self.assertTrue(readded.startswith("🔁 "))
        self.assertIn(" → @bob — 💡", readded)
        self.assertIn(readded.replace("@bob —", "@bob (by @dave) —"), await self.command("!w"))
        self.assertEqual(len(self.requests), 3)

    async def test_approval_with_comments_keeps_the_marker_before_the_title(self):
        self.responses["12"] = {"state": "open", "title": "Improve search"}
        await self.command(f"!wadd {GITHUB}12 @bob")
        await self.command("!wdone 12 comments", username="bob", user_id=2)
        await self.command("!wme")
        self.assertRegex(self.send.await_args.args[1],
                         r"backend/12</a> — 💬 approved with comments by @bob on \w+ \d+ — Improve search")

    async def test_api_errors_never_remove_entries_or_break_commands(self):
        self.responses = {
            "1": httpx.ReadTimeout("confidential details"), "2": httpx.Response(404),
            "3": httpx.Response(429), "4": httpx.Response(200, text="bad json"),
            "5": {"state": "unexpected"}, "6": httpx.Response(401), "7": httpx.Response(500),
            "8": {"state": "open", "title": "Old"}, "9": {"state": "closed", "merged": False},
        }
        with self.assertLogs("review_api", level="WARNING") as logs:
            response = await self.command("!wadd " + " ".join(GITHUB + number for number in self.responses))
            self.assertEqual(response.count(" — "), 1)
            self.assertIn(" — Old", response)
            self.responses["8"] = {"state": "open", "title": "New"}
            await sync_reviews(self.app, self.db)
            self.responses["8"] = httpx.Response(503)
            await sync_reviews(self.app, self.db)
        self.assertNotIn("confidential", str(logs.output))
        self.assertEqual(len(self.db.get_tasks(GROUP)), 8)
        self.assertIn("(by @dave) — New", await self.command("!w"))
        self.send.assert_awaited_once()
        self.assertIn("❌ Closed", self.send.await_args.kwargs["text"])
        self.assertNotIn(" — ", self.send.await_args.kwargs["text"])

    async def test_grouped_cleanup_preserves_history_and_never_resurrects_old_bounces(self):
        self.responses = {
            "1": {"state": "closed", "merged": True, "title": "Add <auth>"},
            "2": {"state": "closed", "title": "Update login"},
            "3": {"state": "open", "title": "Keep"},
            "4": {"state": "merged", "title": "Ready"},
            "5": {"state": "closed", "merged_at": None, "title": "Replaced"},
        }
        self.finish(GITHUB + "1", "bounce")
        self.add(GITHUB + "01")
        self.add(GITHUB + "1?alias")
        self.add(GITLAB + "2")
        self.add(GITHUB + "3")
        self.finish(GITLAB + "4")
        self.finish(GITHUB + "5", "bounce")
        self.finish(GITHUB + "6", days_ago=15)
        self.finish(GITHUB + "7")
        self.finish(GITHUB + "8", "bounce")
        await self.command("!wmerged 7")
        await self.command("!wclear 8")
        self.send.reset_mock()
        before = self.db.get_review_activity(GROUP, self.since, self.now + timedelta(days=1))

        await sync_reviews(self.app, self.db)
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(self.db.get_finished_reviews(1, "@dave", self.since, GROUP), [])
        self.assertEqual([t.task_id for t in self.db.get_tasks(GROUP)], ["backend/3"])
        self.assertEqual([t.task_id for t in self.db.get_tasks_assigned_to("@alice", GROUP)], ["backend/3"])
        self.assertEqual(self.db.get_review_activity(GROUP, self.since, self.now + timedelta(days=1)), before)
        self.cheer.assert_not_called()
        self.send.assert_awaited_once_with(
            chat_id=GROUP, parse_mode="HTML", disable_web_page_preview=True,
            text=("<b>🧹 Queue updated</b>\n\n<b>✅ Merged</b>\n"
                  f'• <a href="{GITHUB}01">backend/01</a> — Add &lt;auth&gt;\n'
                  f'• <a href="{GITLAB}4">frontend/4</a> — Ready\n\n'
                  "<b>❌ Closed</b>\n"
                  f'• <a href="{GITLAB}2">frontend/2</a> — Update login\n'
                  f'• <a href="{GITHUB}5">backend/5</a> — Replaced\n\n'
                  "1 review remaining"))
        await sync_reviews(self.app, Database(self.db.db_path))
        self.send.assert_awaited_once()
        self.assertEqual(len(self.requests), 6)

    async def test_scope_is_enforced_on_requests_cache_and_delivery(self):
        self.responses = {"1": {"state": "open", "title": "Private"}}
        url = GITHUB + "1"
        self.add(url)
        self.add(url, -1002)
        self.add(GITHUB + "2", -1002)
        self.add(GITLAB.replace("git.example", "other.example") + "3")
        self.assertEqual(await self.command(f"!wadd {GITHUB}4", -1002), "")
        await sync_reviews(self.app, self.db)
        await send_reminder(-1002, self.app, self.db)
        self.assertEqual(len(self.requests), 1)
        self.send.assert_not_awaited()
        self.assertIn("Private", await self.command("!w"))
        self.assertEqual(self.db.review_titles(-1002, {identity(url)}), {})

        data = self.app.bot_data
        self.assertIsNone(await review_titles(data, self.db, -1002, [url], fetch_missing=True))
        data["allowed_group_id"] = None
        self.assertNotIn("Private", await self.command("!w"))
        await sync_reviews(self.app, self.db)
        data["allowed_group_id"] = GROUP
        data["review_api"] = ReviewAPI(gitlab_token="only", gitlab_base_url="https://git.example")
        self.assertNotIn("Private", await self.command("!w"))
        data["review_api"] = None
        self.assertNotIn("Private", await self.command("!w"))
        self.assertEqual(len(self.requests), 1)

    async def test_cache_follows_live_reviews_and_is_never_used_to_decide_cleanup(self):
        self.responses = {
            "1": {"state": "closed", "title": "Reopened"},
            "2": {"state": "open", "title": "Manually cleared"},
            "3": {"state": "open", "title": "Gone"},
        }
        urls = [GITHUB + number for number in self.responses]
        keys = set(map(identity, urls))
        await self.command("!wadd " + " ".join(urls))
        self.assertEqual(len(self.db.review_titles(GROUP, keys)), 3)
        await self.command("!wdone 2", username="bob", user_id=2)
        await self.command("!wmerged 2")
        self.responses["1"] = {"state": "open", "title": "New title"}
        self.responses["3"] = {"state": "closed"}
        await sync_reviews(self.app, self.db)
        self.assertEqual(self.db.review_titles(GROUP, keys), {identity(urls[0]): "New title"})
        self.assertIn("backend/3</a> — Gone", self.send.await_args.kwargs["text"])
        self.assertEqual([task.task_id for task in self.db.get_tasks(GROUP)], ["backend/1"])

    async def test_manual_actions_while_fetching_win_over_stale_cleanup(self):
        first = self.add(GITHUB + "1")
        second = self.add(GITHUB + "2")
        self.finish(GITLAB + "3")
        self.finish(GITLAB + "4", "bounce")

        async def during_lookup(request):
            if request.url.path.endswith("/1"):
                self.db.complete_tasks(GROUP, [first.id, second.id], "done", "@bob", 2)
                self.add(GITHUB + "1")
                await self.command("!wmerged 3")
                self.add(GITLAB + "4")
            return httpx.Response(200, json={"state": "closed"})

        self.app.bot_data["review_api"].transport = httpx.MockTransport(during_lookup)
        await sync_reviews(self.app, self.db)
        self.assertEqual([t.task_id for t in self.db.get_tasks(GROUP)], ["backend/1", "frontend/4"])
        self.assertEqual([r.task_id for r in self.db.get_finished_reviews(1, "@dave", self.since, GROUP)], ["backend/2"])
        self.send.assert_not_awaited()

    async def test_competing_cycles_announce_only_committed_changes_once(self):
        self.add(GITHUB + "1")
        self.finish(GITLAB + "2")
        self.responses = {"1": {"state": "closed"}, "2": {"state": "merged"}}
        await asyncio.gather(sync_reviews(self.app, self.db), sync_reviews(self.app, Database(self.db.db_path)))
        self.send.assert_awaited_once()
        self.assertIn("0 reviews remaining", self.send.await_args.kwargs["text"])
        self.assertFalse(self.db.has_tasks(GROUP))
        self.assertFalse(self.db.get_finished_reviews(1, "@dave", self.since, GROUP))

    async def test_transaction_rolls_back_without_notification_and_telegram_timeout_does_not_repeat(self):
        self.add(GITHUB + "1")
        self.add(GITHUB + "2")
        self.responses = {"1": {"state": "closed"}, "2": {"state": "closed"}}
        with self.db._get_connection() as conn:
            conn.execute("""
                CREATE TRIGGER fail_delete BEFORE DELETE ON tasks WHEN old.task_id = 'backend/2'
                BEGIN SELECT RAISE(ABORT, 'delete failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            await sync_reviews(self.app, self.db)
        self.assertEqual(len(self.db.get_tasks(GROUP)), 2)
        self.send.assert_not_awaited()

        with self.db._get_connection() as conn:
            conn.execute("DROP TRIGGER fail_delete")
        self.send.side_effect = TimedOut()
        with self.assertLogs("review_sync", level="WARNING"):
            await sync_reviews(self.app, self.db)
        await sync_reviews(self.app, self.db)
        self.send.assert_awaited_once()
        self.assertFalse(self.db.has_tasks(GROUP))
        self.assertFalse(self.db.get_review_activity(GROUP, self.since, self.now + timedelta(days=1)))

    async def test_startup_sync_runs_after_group_verification_and_repeats_every_five_minutes(self):
        self.add(GITHUB + "1")
        self.responses["1"] = {"state": "closed", "merged_at": "2026-11-10T12:00:00Z"}
        self.app.bot.get_chat = AsyncMock(return_value=SimpleNamespace(type="supergroup"))
        sent = asyncio.Event()
        self.send.side_effect = lambda **kwargs: sent.set()
        with patch("scheduler._scheduler", None):
            await bot.post_init(self.app)
            try:
                await asyncio.wait_for(sent.wait(), timeout=2)
                job = self.app.bot_data["scheduler"].get_job("review_sync")
                self.assertEqual(job.trigger.interval, timedelta(minutes=5))
                self.assertEqual(job.max_instances, 1)
                self.assertTrue(job.coalesce)
                self.app.bot.get_chat.assert_awaited_once_with(GROUP)
                self.assertIn("✅ Merged", self.send.await_args.kwargs["text"])
            finally:
                await bot.post_stop(self.app)
                await asyncio.sleep(0)

    def test_large_batch_stays_in_one_message(self):
        target = SyncTarget("backend/1", GITHUB + "1")
        message = cleanup_message([(target, "💡" * 50)] * 60, [(target, None)], 3)
        self.assertLessEqual(visible_length(message), MESSAGE_LIMIT)
        self.assertIn("Merged (60)", message)
        self.assertIn("Closed (1)", message)
        self.assertIn("3 reviews remaining", message)
