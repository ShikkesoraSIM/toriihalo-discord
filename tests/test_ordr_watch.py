import asyncio
import importlib
import sys
import types
import unittest


def _install_stubs_if_missing() -> None:
    if "httpx" not in sys.modules:
        httpx_mod = types.ModuleType("httpx")

        class TimeoutException(Exception):
            pass

        class TransportError(Exception):
            pass

        class AsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def aclose(self):
                pass

        httpx_mod.TimeoutException = TimeoutException
        httpx_mod.TransportError = TransportError
        httpx_mod.AsyncClient = AsyncClient
        sys.modules["httpx"] = httpx_mod

    if "discord" not in sys.modules:
        discord_mod = types.ModuleType("discord")
        ext_mod = types.ModuleType("discord.ext")
        commands_mod = types.ModuleType("discord.ext.commands")
        tasks_mod = types.ModuleType("discord.ext.tasks")

        class Color:
            @staticmethod
            def from_rgb(r, g, b):
                return (r, g, b)

        class DiscordException(Exception):
            pass

        class NotFound(DiscordException):
            pass

        class Embed:
            def __init__(self, color=None):
                self.color = color
                self.author = None
                self.description = None
                self.fields = []

            def set_author(self, name=""):
                self.author = name

            def add_field(self, name="", value="", inline=False):
                self.fields.append((name, value, inline))

        class AllowedMentions:
            @staticmethod
            def none():
                return object()

        class Cog:
            pass

        def command(**kwargs):
            return lambda fn: fn

        def is_owner():
            return lambda fn: fn

        def loop(**kwargs):
            def decorator(fn):
                class LoopWrapper:
                    def __init__(self, f):
                        self.f = f
                        self.seconds = kwargs.get("seconds", 4.0)

                    def start(self):
                        pass

                    def cancel(self):
                        pass

                    def before_loop(self, hook):
                        return hook

                    def change_interval(self, seconds=4.0):
                        self.seconds = seconds

                    def __call__(self, *a, **kw):
                        return self.f(*a, **kw)

                return LoopWrapper(fn)

            return decorator

        discord_mod.Color = Color
        discord_mod.DiscordException = DiscordException
        discord_mod.NotFound = NotFound
        discord_mod.Embed = Embed
        discord_mod.AllowedMentions = AllowedMentions
        discord_mod.TextChannel = object
        discord_mod.Message = object

        commands_mod.Cog = Cog
        commands_mod.Context = object
        commands_mod.command = command
        commands_mod.is_owner = is_owner
        tasks_mod.loop = loop

        ext_mod.commands = commands_mod
        ext_mod.tasks = tasks_mod
        discord_mod.ext = ext_mod

        sys.modules["discord"] = discord_mod
        sys.modules["discord.ext"] = ext_mod
        sys.modules["discord.ext.commands"] = commands_mod
        sys.modules["discord.ext.tasks"] = tasks_mod


_install_stubs_if_missing()
ordr_watch = importlib.import_module("bot.cogs.ordr_watch")


class FakeResponse:
    def __init__(self, status_code: int, headers: dict | None = None):
        self.status_code = status_code
        self.headers = headers or {}


class FakeHttpClient:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    async def head(self, url, follow_redirects=False):
        self.calls.append((url, follow_redirects))
        if self.exc is not None:
            raise self.exc
        return self.response


class OrdrWatchTests(unittest.TestCase):
    def test_is_allowed_video_url_strict(self):
        self.assertTrue(ordr_watch.is_allowed_video_url("https://files.catbox.moe/abc123.mp4"))
        self.assertTrue(ordr_watch.is_allowed_video_url("https://files.catbox.moe/A1b2C3d4.mp4"))
        self.assertTrue(ordr_watch.is_allowed_video_url("https://dl.issou.best/ordr/videos/render123456.mp4"))

        bad_urls = [
            "",
            "http://files.catbox.moe/abc123.mp4",
            "https://evil.example/abc123.mp4",
            "https://files.catbox.moe/abc123.webm",
            "https://files.catbox.moe/abc123.mp4?download=1",
            "https://files.catbox.moe/abc123.mp4#frag",
            "https://user@files.catbox.moe/abc123.mp4",
            "https://files.catbox.moe:443/abc123.mp4",
            "https://files.catbox.moe/nested/abc123.mp4",
            "https://dl.issou.best/ordr/../secret.mp4",
            "https://127.0.0.1/abc123.mp4",
        ]
        for url in bad_urls:
            self.assertFalse(ordr_watch.is_allowed_video_url(url), f"Expected rejection for {url}")

    def test_verify_playable_mp4_checks_status_type_size_and_redirects(self):
        ok_client = FakeHttpClient(FakeResponse(200, {"content-type": "video/mp4", "content-length": "1234567"}))
        res = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=ok_client))
        self.assertTrue(res.ok)
        self.assertEqual(ok_client.calls[0], ("https://files.catbox.moe/abc123.mp4", False))

        redirect_client = FakeHttpClient(FakeResponse(302, {"location": "https://evil.example/x.mp4"}))
        res_redir = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=redirect_client))
        self.assertFalse(res_redir.ok)
        self.assertFalse(res_redir.transient)

        html_client = FakeHttpClient(FakeResponse(200, {"content-type": "text/html", "content-length": "500"}))
        res_html = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=html_client))
        self.assertFalse(res_html.ok)
        self.assertFalse(res_html.transient)

        big_client = FakeHttpClient(FakeResponse(200, {"content-type": "video/mp4", "content-length": str(210 * 1024 * 1024)}))
        res_big = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=big_client))
        self.assertFalse(res_big.ok)
        self.assertFalse(res_big.transient)

        missing_client = FakeHttpClient(FakeResponse(404))
        res_404 = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=missing_client))
        self.assertFalse(res_404.ok)
        self.assertTrue(res_404.transient)

        class FakeStreamContext:
            def __init__(self, response):
                self._response = response

            async def __aenter__(self):
                return self._response

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class FakeRangeStreamClient:
            def __init__(self, response):
                self.response = response
                self.calls = []

            def stream(self, method, url, headers=None, follow_redirects=False):
                self.calls.append((method, url, headers, follow_redirects))
                return FakeStreamContext(self.response)

        range_ok = FakeRangeStreamClient(
            FakeResponse(206, {"content-type": "video/mp4", "content-length": "1", "content-range": "bytes 0-0/35123456"})
        )
        res_206 = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=range_ok))
        self.assertTrue(res_206.ok)
        self.assertEqual(range_ok.calls[0][0], "GET")
        self.assertEqual(range_ok.calls[0][2]["Range"], "bytes=0-0")

        range_too_big = FakeRangeStreamClient(
            FakeResponse(206, {"content-type": "video/mp4", "content-length": "1", "content-range": f"bytes 0-0/{210 * 1024 * 1024}"})
        )
        res_206_big = asyncio.run(ordr_watch.verify_playable_mp4("https://files.catbox.moe/abc123.mp4", client=range_too_big))
        self.assertFalse(res_206_big.ok)
        self.assertFalse(res_206_big.transient)

    def test_progress_embed_branding_and_uploading_state(self):
        async def _run():
            fake_bot = types.SimpleNamespace()
            cog = ordr_watch.OrdrWatchCog(fake_bot)
            if hasattr(cog.poll_renders, "cancel"):
                cog.poll_renders.cancel()
            return cog

        cog = asyncio.run(_run())

        e_queued_local = cog._progress_embed({"username": "Alice", "status": "queued", "beatmap_title": "Test Map", "fps": 60})
        self.assertIn("Starting local render", e_queued_local.fields[0][1])
        self.assertNotIn("o!rdr", e_queued_local.fields[0][1].lower())

        e_queued_ordr = cog._progress_embed({"username": "Alice", "status": "queued", "beatmap_title": "Test Map"})
        self.assertIn("Waiting in o!rdr's queue", e_queued_ordr.fields[0][1])

        e_upload = cog._progress_embed({"username": "Alice", "status": "uploading", "beatmap_title": "Test Map"})
        self.assertIn("uploading", e_upload.author.lower())
        self.assertIn("Catbox", e_upload.fields[0][1])

    def test_final_header_uses_toriinova_web_url(self):
        async def _run():
            fake_bot = types.SimpleNamespace(api=types.SimpleNamespace(web_base_url="https://toriinova.com"))
            cog = ordr_watch.OrdrWatchCog(fake_bot)
            if hasattr(cog.poll_renders, "cancel"):
                cog.poll_renders.cancel()
            return cog

        cog = asyncio.run(_run())
        header = cog._final_header(
            {
                "username": "TestUser",
                "user_id": 42,
                "player_username": "PlayerTwo",
                "player_user_id": 99,
                "beatmap_title": "Test Map [Insane]",
                "beatmapset_id": 1234,
                "beatmap_online_id": 5678,
                "gamemode": "osu",
            }
        )
        self.assertIn("https://toriinova.com/users/42", header)
        self.assertIn("https://toriinova.com/users/99", header)
        self.assertIn("https://toriinova.com/beatmapsets/1234#osu/5678", header)

    def test_is_allowed_render_format_720p_1080p_30_60(self):
        for payload in (
            {},
            {"resolution": "720p30", "fps": 30},
            {"resolution": "720p60", "fps": 60},
            {"resolution": "1080p30", "fps": 30},
            {"resolution": "1080p60", "fps": 60},
            {"resolution": "1280x720", "fps": 60},
            {"resolution": "1920x1080", "fps": 30},
        ):
            ok, _ = ordr_watch.is_allowed_render_format(payload)
            self.assertTrue(ok, f"Expected allow for {payload}")

        for bad in (
            {"resolution": "960x540", "fps": 60},
            {"resolution": "540p60", "fps": 60},
            {"resolution": "2560x1440", "fps": 60},
            {"resolution": "1440p60", "fps": 60},
            {"resolution": "1080p120", "fps": 120},
            {"resolution": "1080p", "fps": 120},
            {"resolution": "720p", "fps": 120},
            {"resolution": "1080p30", "fps": 60},
        ):
            ok, reason = ordr_watch.is_allowed_render_format(bad)
            self.assertFalse(ok, f"Expected reject for {bad}")
            self.assertTrue(reason)

    def test_catbox_verify_retries_3_times_then_deletes_message(self):
        class FakePartialMessage:
            def __init__(self, msg_id, events):
                self.msg_id = msg_id
                self.events = events

            async def edit(self, **kwargs):
                self.events.append(("edit", self.msg_id, kwargs.get("embed")))

            async def delete(self):
                self.events.append(("delete", self.msg_id))

        class FakeChannel:
            def __init__(self):
                self.events = []

            def get_partial_message(self, msg_id):
                return FakePartialMessage(msg_id, self.events)

            async def send(self, *args, **kwargs):
                self.events.append(("send", args, kwargs))
                return types.SimpleNamespace(id=999)

        class FakeApi:
            def __init__(self):
                self.dispatched = []

            async def mark_ordr_render_dispatched(self, record_id):
                self.dispatched.append(record_id)

        async def _run():
            api = FakeApi()
            fake_bot = types.SimpleNamespace(
                api=api,
                settings=types.SimpleNamespace(
                    ordr_watch_allowed_hosts=["files.catbox.moe"],
                    ordr_watch_max_video_mb=200,
                    ordr_watch_verify_catbox=True,
                ),
            )
            cog = ordr_watch.OrdrWatchCog(fake_bot)
            if hasattr(cog.poll_renders, "cancel"):
                cog.poll_renders.cancel()
            cog._http_verify_client = FakeHttpClient(FakeResponse(502))
            channel = FakeChannel()
            render = {
                "id": 77,
                "status": "done",
                "username": "Tester",
                "video_url": "https://files.catbox.moe/abc123.mp4",
                "discord_message_id": 555,
            }

            for _ in range(4):
                await cog._process(channel, render)

            return channel.events, api.dispatched

        events, dispatched = asyncio.run(_run())
        edit_events = [e for e in events if e[0] == "edit"]
        delete_events = [e for e in events if e[0] == "delete"]
        send_events = [e for e in events if e[0] == "send"]

        self.assertEqual(len(edit_events), 3)
        self.assertIn("1/3", edit_events[0][2].fields[0][1])
        self.assertIn("2/3", edit_events[1][2].fields[0][1])
        self.assertIn("3/3", edit_events[2][2].fields[0][1])
        self.assertEqual(delete_events, [("delete", 555)])
        self.assertEqual(send_events, [])
        self.assertEqual(dispatched, [77])

    def test_catbox_upload_failure_deletes_progress_message(self):
        class FakePartialMessage:
            def __init__(self, msg_id, events):
                self.msg_id = msg_id
                self.events = events

            async def edit(self, **kwargs):
                self.events.append(("edit", self.msg_id))

            async def delete(self):
                self.events.append(("delete", self.msg_id))

        class FakeChannel:
            def __init__(self):
                self.events = []

            def get_partial_message(self, msg_id):
                return FakePartialMessage(msg_id, self.events)

            async def send(self, *args, **kwargs):
                self.events.append(("send", args))
                return types.SimpleNamespace(id=1000)

        class FakeApi:
            def __init__(self):
                self.dispatched = []

            async def mark_ordr_render_dispatched(self, record_id):
                self.dispatched.append(record_id)

        async def _run():
            api = FakeApi()
            fake_bot = types.SimpleNamespace(api=api, settings=types.SimpleNamespace())
            cog = ordr_watch.OrdrWatchCog(fake_bot)
            if hasattr(cog.poll_renders, "cancel"):
                cog.poll_renders.cancel()
            channel = FakeChannel()
            render = {
                "id": 88,
                "status": "failed",
                "username": "Tester",
                "error_message": "Catbox upload failed after 3 retries: HTTP 502",
                "discord_message_id": 999,
            }
            await cog._process(channel, render)
            return channel.events, api.dispatched

        events, dispatched = asyncio.run(_run())
        self.assertEqual(events, [("delete", 999)])
        self.assertEqual(dispatched, [88])

    def test_ordr_issou_render_posts_directly_even_at_540p(self):
        class FakePartialMessage:
            def __init__(self, msg_id, events):
                self.msg_id = msg_id
                self.events = events

            async def delete(self):
                self.events.append(("delete", self.msg_id))

        class FakeChannel:
            def __init__(self):
                self.events = []

            def get_partial_message(self, msg_id):
                return FakePartialMessage(msg_id, self.events)

            async def send(self, content, **kwargs):
                self.events.append(("send", content))
                return types.SimpleNamespace(id=1234)

        class FakeApi:
            def __init__(self):
                self.dispatched = []
                self.web_base_url = "https://toriinova.com"

            async def mark_ordr_render_dispatched(self, record_id):
                self.dispatched.append(record_id)

        async def _run():
            api = FakeApi()
            fake_bot = types.SimpleNamespace(
                api=api,
                settings=types.SimpleNamespace(
                    ordr_watch_allowed_hosts=list(ordr_watch._DEFAULT_ALLOWED_HOSTS),
                    ordr_watch_max_video_mb=200,
                    ordr_watch_verify_catbox=True,
                    ordr_watch_create_threads=False,
                ),
            )
            cog = ordr_watch.OrdrWatchCog(fake_bot)
            if hasattr(cog.poll_renders, "cancel"):
                cog.poll_renders.cancel()
            channel = FakeChannel()
            render = {
                "id": 99,
                "status": "done",
                "username": "Tester",
                "resolution": "960x540",
                "video_url": "https://dl.issou.best/ordr/videos/render123456.mp4",
                "discord_message_id": 444,
            }
            await cog._process(channel, render)
            return channel.events, api.dispatched

        events, dispatched = asyncio.run(_run())
        self.assertEqual(events[0], ("delete", 444))
        self.assertEqual(events[1][0], "send")
        self.assertIn("https://dl.issou.best/ordr/videos/render123456.mp4", events[1][1])
        self.assertEqual(dispatched, [99])


if __name__ == "__main__":
    unittest.main()
