from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
from urllib.parse import urlsplit

import discord
from discord.ext import commands, tasks
import httpx

from bot.torii_api import ToriiApiError, ToriiApiUnauthorized


logger = logging.getLogger(__name__)

# base del sitio Torii para armar los links (perfil / mapa).
_TORII_WEB = "https://lazer.shikkesora.com"
_MP4_PATH_RE = re.compile(r"^/[A-Za-z0-9_-]{4,64}\.mp4$")
_ORDR_MP4_PATH_RE = re.compile(r"^/[A-Za-z0-9_/-]{4,160}\.mp4$")
_DEFAULT_ALLOWED_HOSTS = ("files.catbox.moe", "dl.issou.best", "apis.issou.best", "ordr.issou.best")
_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)
_ALLOWED_CONTENT_TYPES = {"video/mp4", "application/mp4", "application/octet-stream"}
_ALLOWED_RENDER_RESOLUTIONS = {
    "720p",
    "720p30",
    "720p60",
    "1280x720",
    "1080p",
    "1080p30",
    "1080p60",
    "1920x1080",
}
_ALLOWED_RENDER_FPS = {30, 60}
_RES_FPS_SUFFIX_RE = re.compile(r"^(?:720|1080)p(\d+)$", re.IGNORECASE)
_CATBOX_VERIFY_HEADERS = {
    "User-Agent": "ToriiBot/1.0 (+https://lazer.shikkesora.com)",
    "Range": "bytes=0-0",
}
_MAX_VERIFY_RETRIES = 3
_MAX_VERIFY_ATTEMPTS = _MAX_VERIFY_RETRIES + 1


def _is_catbox_error(error_message: str | None) -> bool:
    return "catbox" in str(error_message or "").lower()


def _is_catbox_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        return (urlsplit(str(url).strip()).hostname or "").lower() == "files.catbox.moe"
    except ValueError:
        return False


def _is_local_render(render: dict) -> bool:
    source = str(render.get("source") or render.get("provider") or "").strip().lower()
    if source in {"local", "catbox"}:
        return True
    if str(render.get("status") or "").strip().lower() == "uploading":
        return True
    if render.get("fps") is not None and str(render.get("fps")).strip() != "":
        return True
    renderer = str(render.get("renderer") or "").strip().lower()
    if renderer.startswith("local"):
        return True
    for key in ("video_url", "progress", "error_message"):
        if "catbox" in str(render.get(key) or "").lower():
            return True
    return False


def is_allowed_render_format(render: dict) -> tuple[bool, str]:
    """Allow Discord posting only for 720p or 1080p replays at 30 or 60 FPS."""
    raw_res = str(render.get("resolution") or "").strip().lower()
    raw_fps = render.get("fps")

    parsed_fps: int | None = None
    if raw_fps is not None and str(raw_fps).strip() != "":
        try:
            parsed_fps = int(raw_fps)
        except (TypeError, ValueError):
            return False, f"Render rejected: unsupported FPS value ({raw_fps!r}). Only 30 or 60 FPS is allowed."
        if parsed_fps not in _ALLOWED_RENDER_FPS:
            return False, f"Render rejected: {parsed_fps} FPS is not allowed for Discord posting (only 720p/1080p at 30/60 FPS)."

    if raw_res:
        if raw_res not in _ALLOWED_RENDER_RESOLUTIONS:
            return False, f"Render rejected: resolution '{raw_res}' is not allowed for Discord posting (only 720p/1080p at 30/60 FPS)."
        match = _RES_FPS_SUFFIX_RE.fullmatch(raw_res)
        if match:
            embedded_fps = int(match.group(1))
            if embedded_fps not in _ALLOWED_RENDER_FPS:
                return False, f"Render rejected: {embedded_fps} FPS is not allowed for Discord posting (only 720p/1080p at 30/60 FPS)."
            if parsed_fps is not None and parsed_fps != embedded_fps:
                return False, "Render rejected: mismatched resolution FPS metadata."

    return True, ""


@dataclass(frozen=True)
class VideoCheckResult:
    ok: bool
    transient: bool = False
    reason: str = ""


def is_allowed_video_url(url: str, allowed_hosts: tuple[str, ...] | list[str] = _DEFAULT_ALLOWED_HOSTS) -> bool:
    """Validate that the render URL is a clean direct HTTPS .mp4 on an allowlisted host (no SSRF/redirects/arbitrary links)."""
    raw = str(url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False

    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False

    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        return False
    if parsed.query or parsed.fragment:
        return False

    host = (parsed.hostname or "").lower()
    normalized_hosts = {str(h).strip().lower() for h in allowed_hosts if str(h).strip()}
    if not host or host not in normalized_hosts:
        return False

    path = parsed.path or ""
    if host == "files.catbox.moe":
        return bool(_MP4_PATH_RE.fullmatch(path))

    if ".." in path or "//" in path:
        return False
    return bool(_ORDR_MP4_PATH_RE.fullmatch(path))


def _extract_total_bytes(headers) -> int | None:
    content_range = (headers.get("content-range") or "").strip()
    if content_range:
        match = _CONTENT_RANGE_TOTAL_RE.fullmatch(content_range)
        if match:
            return int(match.group(1))

    content_length_raw = headers.get("content-length")
    if content_length_raw is not None:
        return int(content_length_raw)
    return None


def _validate_probe_response(status_code: int, headers, max_bytes: int) -> VideoCheckResult:
    if 300 <= status_code < 400:
        return VideoCheckResult(ok=False, transient=False, reason="Render rejected: unexpected redirect on video URL.")

    if status_code in {404, 429} or status_code >= 500:
        return VideoCheckResult(ok=False, transient=True, reason=f"Catbox returned HTTP {status_code} while verifying playback.")

    if status_code not in {200, 206}:
        return VideoCheckResult(ok=False, transient=False, reason=f"Video link returned HTTP {status_code}.")

    try:
        total_bytes = _extract_total_bytes(headers)
    except ValueError:
        return VideoCheckResult(ok=False, transient=False, reason="Invalid Content-Length from Catbox.")

    if total_bytes is not None and (total_bytes <= 0 or total_bytes > max_bytes):
        return VideoCheckResult(ok=False, transient=False, reason="Rendered video exceeds the 200 MB size limit.")

    content_type = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in _ALLOWED_CONTENT_TYPES:
        return VideoCheckResult(ok=False, transient=False, reason=f"Rejected non-MP4 Content-Type: {content_type}.")

    return VideoCheckResult(ok=True)


async def verify_playable_mp4(
    url: str,
    *,
    allowed_hosts: tuple[str, ...] | list[str] = ("files.catbox.moe",),
    max_bytes: int = 200 * 1024 * 1024,
    client: httpx.AsyncClient | None = None,
) -> VideoCheckResult:
    """Verify via redirect-disabled 1-byte Range GET (with User-Agent) that the Catbox MP4 is live, <=200 MB, and an MP4 video."""
    if not is_allowed_video_url(url, allowed_hosts):
        return VideoCheckResult(ok=False, transient=False, reason="Render rejected: video URL is not an allowed HTTPS .mp4 link.")

    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=False,
            headers={"User-Agent": _CATBOX_VERIFY_HEADERS["User-Agent"]},
        )

    try:
        if hasattr(client, "stream"):
            async with client.stream("GET", url, headers=_CATBOX_VERIFY_HEADERS, follow_redirects=False) as resp:
                return _validate_probe_response(resp.status_code, resp.headers, max_bytes)

        resp = await client.head(url, follow_redirects=False)
        return _validate_probe_response(resp.status_code, resp.headers, max_bytes)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        return VideoCheckResult(ok=False, transient=True, reason=f"Temporary error checking Catbox link: {exc}")
    finally:
        if owns_client:
            await client.aclose()


def _masked(text: str, url: str | None) -> str:
    """Masked link de discord [text](<url>). Escapa []( ) del label para no romperlo.
    la url va entre <> para SUPRIMIR el embed del link (sino discord unfurlea la
    pagina de torii arriba del player del video). los mensajes de BOT si renderizan
    masked links en el content, a diferencia de los de usuario."""
    label = str(text).replace("[", "(").replace("]", ")")
    if not url:
        return label
    return f"[{label}](<{url}>)"


# colores por estado del render
_COLOR_QUEUED = discord.Color.from_rgb(255, 211, 110)   # ambar
_COLOR_RENDERING = discord.Color.from_rgb(88, 166, 255)  # azul
_COLOR_DONE = discord.Color.from_rgb(87, 242, 135)       # verde
_COLOR_FAILED = discord.Color.from_rgb(237, 66, 69)      # rojo


class OrdrWatchCog(commands.Cog):
    """Postea + edita en vivo el status de los renders locales compartidos (Catbox MP4).

    Apenas un render compartido arranca en el cliente de Torii, posteamos un
    mensaje ("X is rendering a replay...") y lo VAMOS EDITANDO con el progreso (%, GPU)
    hasta que termina y se sube a Catbox; ahi verificamos que el MP4 sea reproducible,
    editamos/posteamos el link limpio para que Discord despliegue el autoplayer y
    abrimos el thread de discusion.
    """

    def __init__(self, bot) -> None:
        self.bot = bot
        # record_id -> ultimo (status, progress, renderer) que dibujamos, para no
        # spamear ediciones cuando el progreso no cambio nada.
        self._last_drawn: dict[int, tuple] = {}
        # record_ids que ya finalizamos esta sesion: guard extra contra doble-post
        # del mensaje final si el dispatch al server tarda/falla y el render sigue
        # apareciendo en /active un ciclo mas.
        self._finalized: set[int] = set()
        self._verify_attempts: dict[int, int] = {}
        self._http_verify_client = httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=False,
            headers={"User-Agent": _CATBOX_VERIFY_HEADERS["User-Agent"]},
        )
        self.poll_renders.start()

    def cog_unload(self) -> None:
        self.poll_renders.cancel()
        asyncio.create_task(self._http_verify_client.aclose())

    async def _resolve_channel(self) -> discord.TextChannel | None:
        channel_id = self.bot.settings.ordr_watch_channel_id or self.bot.settings.mod_alert_channel_id
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                logger.warning("Failed to fetch ordr watch channel %s: %s", channel_id, exc)
                return None
        if isinstance(channel, discord.TextChannel):
            return channel
        logger.warning("Configured ordr watch channel %s is not a text channel.", channel_id)
        return None

    @tasks.loop(seconds=4.0)
    async def poll_renders(self) -> None:
        poll_seconds = max(3.0, float(self.bot.settings.ordr_watch_poll_seconds))
        if abs(self.poll_renders.seconds - poll_seconds) > 0.001:
            self.poll_renders.change_interval(seconds=poll_seconds)

        channel = await self._resolve_channel()
        if channel is None or not self.bot.settings.mod_alert_token:
            return

        try:
            renders = await self.bot.api.get_active_ordr_renders(limit=15)
        except ToriiApiUnauthorized as exc:
            logger.warning("Ordr render polling unauthorized: %s", exc)
            return
        except ToriiApiError as exc:
            logger.warning("Ordr render polling failed: %s", exc)
            return
        except Exception as exc:
            logger.exception("Unexpected error while polling ordr renders: %s", exc)
            return

        for render in renders:
            try:
                await self._process(channel, render)
            except Exception as exc:
                logger.exception("Failed to process ordr render %s: %s", render.get("id"), exc)

    async def _process(self, channel: discord.TextChannel, render: dict) -> None:
        record_id = int(render["id"])
        status = str(render.get("status") or "queued")
        progress = str(render.get("progress") or "")
        renderer = render.get("renderer")
        message_id = render.get("discord_message_id")
        video_url = render.get("video_url")

        # ya lo cerramos esta sesion: no re-postear el final aunque siga en /active.
        if record_id in self._finalized:
            return

        if status != "failed" and _is_local_render(render):
            fmt_ok, fmt_reason = is_allowed_render_format(render)
            if not fmt_ok:
                logger.warning("Rejected render %s format (%s): %s", record_id, render.get("resolution"), fmt_reason)
                failed_render = {**render, "error_message": fmt_reason}
                await self._post_failed(channel, failed_render, message_id)
                await self._finalize(record_id)
                return

        # TERMINAL: video listo. Verificamos estrictamente que sea un .mp4 valido en
        # Catbox (y que ya responda playable) o un .mp4 permitido de o!rdr antes de
        # borrar el mensaje de progreso y postear el link para que Discord despliegue el autoplayer.
        if status == "done" and video_url:
            allowed_hosts = getattr(self.bot.settings, "ordr_watch_allowed_hosts", list(_DEFAULT_ALLOWED_HOSTS))
            max_bytes = max(1, int(getattr(self.bot.settings, "ordr_watch_max_video_mb", 200))) * 1024 * 1024
            verify_live = bool(getattr(self.bot.settings, "ordr_watch_verify_catbox", True))

            if verify_live and _is_catbox_url(str(video_url)):
                check = await verify_playable_mp4(
                    str(video_url),
                    allowed_hosts=allowed_hosts,
                    max_bytes=max_bytes,
                    client=self._http_verify_client,
                )
            elif is_allowed_video_url(str(video_url), allowed_hosts):
                check = VideoCheckResult(ok=True)
            else:
                check = VideoCheckResult(
                    ok=False,
                    transient=False,
                    reason="Render rejected: video URL is not an allowed HTTPS .mp4 link.",
                )

            if not check.ok:
                attempts = self._verify_attempts.get(record_id, 0) + 1
                self._verify_attempts[record_id] = attempts
                if check.transient and attempts < _MAX_VERIFY_ATTEMPTS:
                    verifying_render = {
                        **render,
                        "status": "uploading",
                        "progress": f"Catbox error — retrying verification ({attempts}/{_MAX_VERIFY_RETRIES})…",
                    }
                    await self._upsert_progress(channel, record_id, verifying_render, message_id)
                    return

                logger.warning("Rejected render %s video URL (%s) after retries: %s", record_id, video_url, check.reason)
                await self._delete_progress_message(channel, message_id)
                await self._finalize(record_id)
                return

            self._verify_attempts.pop(record_id, None)
            await self._post_final(channel, render, message_id)
            await self._finalize(record_id)
            return

        if status == "failed":
            self._verify_attempts.pop(record_id, None)
            if _is_catbox_error(render.get("error_message")):
                logger.warning("Render %s failed due to Catbox error (%s); deleting progress message.", record_id, render.get("error_message"))
                await self._delete_progress_message(channel, message_id)
                await self._finalize(record_id)
                return

            await self._post_failed(channel, render, message_id)
            await self._finalize(record_id)
            return

        # EN CURSO (queued/rendering/uploading): postear/editar el embed de status en vivo.
        await self._upsert_progress(channel, record_id, render, message_id)

    async def _upsert_progress(
        self,
        channel: discord.TextChannel,
        record_id: int,
        render: dict,
        message_id,
    ) -> None:
        status = str(render.get("status") or "queued")
        progress = str(render.get("progress") or "")
        renderer = render.get("renderer")
        signature = (status, progress, renderer)
        if message_id and self._last_drawn.get(record_id) == signature:
            return

        embed = self._progress_embed(render)

        if not message_id:
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            logger.info("Posted live-status message for render %s (status=%s)", record_id, status)
            try:
                await self.bot.api.set_ordr_render_message(record_id, message.id)
            except Exception as exc:
                logger.warning("Could not store discord message id for render %s: %s", record_id, exc)
        else:
            try:
                await channel.get_partial_message(int(message_id)).edit(
                    embed=embed, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.NotFound:
                message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                try:
                    await self.bot.api.set_ordr_render_message(record_id, message.id)
                except Exception:
                    pass
            except discord.DiscordException as exc:
                logger.warning("Could not edit render message %s: %s", record_id, exc)
                return

        self._last_drawn[record_id] = signature

    async def _post_final(self, channel: discord.TextChannel, render: dict, old_message_id) -> None:
        """Al terminar: borra el mensaje de progreso y postea uno NUEVO con solo el
        link (player embebido) + abre el thread ahi. si no hubo mensaje de progreso
        (render muy rapido), va directo al mensaje del video."""
        video_url = str(render.get("video_url") or "").strip()
        if not video_url:
            return

        # borrar el mensaje de progreso: su lugar lo toma el mensaje del video. (un
        # embed propio del bot bloquea el auto-embed del link, por eso va aparte.)
        if old_message_id:
            try:
                await channel.get_partial_message(int(old_message_id)).delete()
            except discord.DiscordException:
                pass

        # titulo con links: quien lo pidio, de QUIEN es la replay, y el mapa (todos
        # clickeables). el link del video va aparte (bare) para que embeba el player.
        content = f"{self._final_header(render)}\n{video_url}"
        message = await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
        logger.info("Posted final video for render %s", render.get("id"))
        # el resto (verificar embed + abrir thread) corre en una task aparte para no
        # frenar el poll. el thread se abre recien a los ~8s: si se abre antes de que
        # el embed renderice, el chip del thread desaparece visualmente (bug del
        # cliente de discord).
        asyncio.create_task(self._settle_final_message(channel, message, content, render))

    async def _settle_final_message(
        self,
        channel: discord.TextChannel,
        message: discord.Message,
        content: str,
        render: dict,
    ) -> None:
        try:
            await asyncio.sleep(8)

            # a veces discord crawlea el link de Catbox antes de que su proxy lo
            # termine de cachear -> queda sin embed/player. si a los 8s no hay
            # embed de video, reposteamos hasta 2 veces para forzar un crawl fresco.
            for attempt in range(2):
                try:
                    fresh = await channel.fetch_message(message.id)
                    if fresh.embeds:
                        break
                    logger.info("Render %s message has no embed (attempt %s); reposting", render.get("id"), attempt + 1)
                    await message.delete()
                    message = await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
                    await asyncio.sleep(8)
                except discord.DiscordException as exc:
                    logger.warning("Embed check failed for render %s: %s", render.get("id"), exc)
                    break

            if self.bot.settings.ordr_watch_create_threads:
                await self._try_thread(message, render)
        except Exception as exc:
            logger.warning("Settle task failed for render %s: %s", render.get("id"), exc)

    def _web_base_url(self) -> str:
        api = getattr(self.bot, "api", None)
        base = getattr(api, "web_base_url", None) if api is not None else None
        return str(base).rstrip("/") if base else _TORII_WEB

    def _final_header(self, render: dict) -> str:
        """'🎬 [submitter] rendered a replay played by [player] on [map]' con links."""
        web_base = self._web_base_url()
        submitter = str(render.get("username") or "someone")
        submitter_id = render.get("user_id")
        player = render.get("player_username")
        player_id = render.get("player_user_id")
        title = str(render.get("beatmap_title") or "").strip()
        setid = render.get("beatmapset_id")
        mapid = render.get("beatmap_online_id")
        mode = str(render.get("gamemode") or "osu")

        sub = _masked(submitter, f"{web_base}/users/{submitter_id}" if submitter_id else None)

        if title and setid and mapid:
            map_part = _masked(title, f"{web_base}/beatmapsets/{setid}#{mode}/{mapid}")
        elif title:
            map_part = _masked(title, None)
        else:
            map_part = "a replay"

        same = player and player_id and submitter_id and str(player_id) == str(submitter_id)
        if same:
            return f"\N{CLAPPER BOARD} {sub} rendered their replay on {map_part}"
        if player:
            plink = _masked(player, f"{web_base}/users/{player_id}" if player_id else None)
            return f"\N{CLAPPER BOARD} {sub} rendered a replay played by {plink} on {map_part}"
        return f"\N{CLAPPER BOARD} {sub} rendered a replay on {map_part}"

    async def _delete_progress_message(self, channel: discord.TextChannel, message_id) -> None:
        if not message_id:
            return
        try:
            await channel.get_partial_message(int(message_id)).delete()
        except discord.NotFound:
            pass
        except discord.DiscordException as exc:
            logger.warning("Could not delete progress message %s: %s", message_id, exc)

    async def _post_failed(self, channel: discord.TextChannel, render: dict, message_id) -> None:
        username = str(render.get("username") or "someone")
        embed = discord.Embed(color=_COLOR_FAILED)
        embed.set_author(name=f"{username}'s render failed")
        embed.description = str(render.get("error_message") or "Torii couldn't render this replay.")
        if message_id:
            try:
                await channel.get_partial_message(int(message_id)).edit(
                    embed=embed, allowed_mentions=discord.AllowedMentions.none()
                )
                return
            except discord.DiscordException:
                pass
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _finalize(self, record_id: int) -> None:
        """Marca dispatched (deja de aparecer en /active) + limpia el cache."""
        self._finalized.add(record_id)
        try:
            await self.bot.api.mark_ordr_render_dispatched(record_id)
        except Exception as exc:
            logger.warning("Could not mark render %s dispatched: %s", record_id, exc)
        self._last_drawn.pop(record_id, None)
        self._verify_attempts.pop(record_id, None)

    def _progress_embed(self, render: dict) -> discord.Embed:
        username = str(render.get("username") or "someone")
        title = str(render.get("beatmap_title") or "").strip()
        status = str(render.get("status") or "queued")
        progress = str(render.get("progress") or "").strip()
        renderer = render.get("renderer")

        uploading = status == "uploading"
        rendering = status == "rendering" or uploading
        embed = discord.Embed(color=_COLOR_RENDERING if rendering else _COLOR_QUEUED)
        if uploading:
            verb = "is uploading a rendered replay"
        elif rendering:
            verb = "is rendering a replay"
        else:
            verb = "queued a replay"
        embed.set_author(name=f"{username} {verb}")
        if title:
            embed.description = f"**{title}**"

        queued_default = "Starting local render…" if _is_local_render(render) else "Waiting in o!rdr's queue…"
        default_line = "Uploading to Catbox…" if uploading else ("Rendering…" if rendering else queued_default)
        status_line = progress or default_line
        if renderer and rendering and not uploading:
            status_line = f"{status_line} · on {renderer}"
        embed.add_field(name="Status", value=status_line, inline=False)
        return embed

    async def _try_thread(self, message: discord.Message, render: dict) -> None:
        # el thread para hablar del replay. abre en el mensaje del video. reintenta
        # una vez si el primer intento falla (rate limit / hiccup momentaneo de la API).
        player = str(render.get("player_username") or render.get("username") or "replay")
        title = str(render.get("beatmap_title") or "").strip()
        name = f"\N{SPEECH BALLOON} {player}"
        if title:
            name = f"\N{SPEECH BALLOON} {player} - {title}"[:100]

        for attempt in (1, 2):
            try:
                thread = await message.create_thread(name=name, auto_archive_duration=1440)
                logger.info("Opened thread for render %s (id=%s)", render.get("id"), thread.id)
                # mensajito inicial: un thread vacio casi no se ve en el cliente de
                # discord (el chip aparece recien con mensajes adentro). con esto el
                # "1 Message" queda siempre visible abajo del video.
                try:
                    await thread.send(f"talk about {player}'s play here!")
                except discord.DiscordException as exc:
                    logger.warning("Could not send thread starter for render %s: %s", render.get("id"), exc)
                return
            except discord.DiscordException as exc:
                if attempt == 1:
                    logger.warning("Thread create failed for render %s (retrying): %s", render.get("id"), exc)
                    await asyncio.sleep(2)
                    continue
                logger.warning("Could not create thread for render %s: %s", render.get("id"), exc)

    @poll_renders.before_loop
    async def before_poll_renders(self) -> None:
        await self.bot.wait_until_ready()

    @commands.command(name="ordrwatch", aliases=["renderwatch"])
    @commands.is_owner()
    async def manual_poll(self, ctx: commands.Context) -> None:
        await self.poll_renders()
        await ctx.reply("torii render watch tick done", mention_author=False)


async def setup(bot) -> None:
    await bot.add_cog(OrdrWatchCog(bot))
