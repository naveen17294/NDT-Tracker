import asyncio
import hashlib
import logging
import re
import sys
import time
from collections import OrderedDict

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import GetWebPagePreviewRequest
from telethon.tl.types import (
    Channel,
    MessageMediaWebPage,
    WebPage,
    WebPageEmpty,
    WebPagePending,
)

import product_key as pkey
from config import (
    API_HASH,
    API_ID,
    ENABLE_HTML_SCRAPER,
    OWNER_ID,
    PREVIEW_CACHE_SIZE,
    PREVIEW_CACHE_TTL,
    PREVIEW_MAX_URLS,
    PREVIEW_RETRIES,
    PREVIEW_RETRY_DELAY,
    RESOLVE_MAX_URLS,
    RESOLVE_SHORT_LINKS,
    SESSION_NAME,
    SESSION_STRING,
    URL_SHORTENERS,
    WATCHLIST_CACHE_TTL,
)
from database import Database
from keyword_matcher import KeywordMatcher
from link_scraper import LinkScraper
from notifier import Notifier
from price_extractor import PriceExtractor
from utils import clean_text, extract_urls, format_price, remove_emojis

logger = logging.getLogger(__name__)


class ChannelMonitor:
    """
    Telethon UserClient that monitors deal channels for matching products.

    Pipeline (preview-first — see _resolve_preview):
    1. New message arrives in a monitored channel
    2. Read Telegram's NATIVE link preview off the message, if the channel left it on
    3. Match message text + preview against the watchlist (keyword_matcher)
    4. Still no match — ask Telegram's servers to RENDER a preview for each URL
    5. Only if Telegram gives us nothing — fall back to the HTML scraper (link_scraper)
    6. Extract price, deduplicate, notify
    """

    def __init__(self, bot_instance):
        """
        Args:
            bot_instance: python-telegram-bot Bot for sending notifications
        """
        if SESSION_STRING:
            logger.info("Using StringSession for authentication.")
            session = StringSession(SESSION_STRING)
        else:
            logger.info("Using local SQLite session file.")
            session = SESSION_NAME

        self.client = TelegramClient(session, API_ID, API_HASH)
        self.matcher = KeywordMatcher()
        self.scraper = LinkScraper()
        self.price_extractor = PriceExtractor()
        self.db = Database()
        self.notifier = Notifier(bot_instance)
        self.paused = False
        self._authorized = False
        self.auth_failed = False
        self._handler_registered = False
        self._monitored_channel_ids = set()

        # Bot 2. Set by bot.py after the mirror's Telegram connection is up, and left
        # as None when BOT2_TOKEN is not configured — the monitor works either way and
        # never waits on it. Mirroring runs as a detached task so its rate limiting
        # cannot delay a watchlist alert.
        self.mirror = None
        self._mirror_tasks = set()

        # ── Bounded in-memory caches ──
        # Telegram preview lookups are network calls; deal channels repost the same
        # affiliate link constantly, so cache resolved previews. OrderedDict + explicit
        # cap gives us true LRU eviction instead of a dict that only ever grows.
        self._preview_cache = OrderedDict()  # url -> (title, description, timestamp)
        # Product keys derived from Telegram's resolved WebPage.url (not the original
        # short link). Lets us dedup even when the redirect resolution HTTP call fails.
        self._preview_key_cache = {}         # original_short_url -> product_key string
        # The watchlist was previously re-read from SQLite on every single message.
        self._watchlist_cache = None
        self._watchlist_cache_at = 0.0

        # ── Per-deal async locks (Fix: TOCTOU race condition) ──
        # Two channels posting the same deal within ~1 second spawn two concurrent
        # asyncio tasks. Without a lock, both call is_deal_seen() before either saves,
        # both see False, and both alert. The lock makes check+save atomic per hash.
        self._deal_locks: dict = {}
        self._deal_locks_guard = asyncio.Lock()  # protects the dict itself

    def _register_message_handler(self):
        """Attach Telethon's NewMessage handler once."""
        if self._handler_registered:
            return

        @self.client.on(events.NewMessage)
        async def on_new_message(event):
            try:
                await self._handle_message(event)
            except Exception as e:
                # One malformed message must never kill the event handler and take
                # the whole monitor offline.
                logger.exception(f"Error handling message: {e}")

        self._handler_registered = True

    async def start(self):
        """Start the Telethon client and register event handlers."""
        await self.db.init()
        await self.client.connect()
        if not await self.client.is_user_authorized():
            if SESSION_STRING or not sys.stdin.isatty():
                self._authorized = False
                self.auth_failed = True
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                raise RuntimeError(
                    "Telethon session is not authorized (SESSION_STRING expired or revoked). "
                    "Regenerate it locally with `python generate_session.py` and update SESSION_STRING."
                )
            await self.client.start(phone=lambda: input('Enter phone number: '))

        self._authorized = True
        self.auth_failed = False
        logger.info("Telethon client started")

        # Load active channels
        await self.refresh_channels()

        self._register_message_handler()
        await self._warm_dialog_cache()
        logger.info(f"Monitoring {len(self._monitored_channel_ids)} channels")

    async def _warm_dialog_cache(self):
        """
        Populate Telethon's entity and channel-pts cache after connecting.

        StringSession holds no entities or channel pts states across restarts, so
        UpdateChannelTooLong / pts gaps cannot fetch getChannelDifference until
        get_dialogs() loads access_hashes and initial channel pts.
        """
        try:
            dialogs = await self.client.get_dialogs(limit=None)
            logger.info(f"Synced {len(dialogs)} Telethon dialogs into update cache")
        except Exception as e:
            logger.warning(f"Could not sync Telethon dialogs at startup: {e}")

    async def refresh_channels(self):
        """Reload active channels from database."""
        channels = await self.db.get_active_channels()
        self._monitored_channel_ids = {ch['channel_id'] for ch in channels}
        logger.info(f"Refreshed channels: {len(self._monitored_channel_ids)} active")

    def invalidate_watchlist_cache(self):
        """Drop the cached watchlist so the next message re-reads it from SQLite."""
        self._watchlist_cache = None
        self._watchlist_cache_at = 0.0

    async def _get_watchlist(self):
        """Watchlist, cached for WATCHLIST_CACHE_TTL seconds."""
        now = time.time()
        if self._watchlist_cache is not None and (now - self._watchlist_cache_at) < WATCHLIST_CACHE_TTL:
            return self._watchlist_cache
        self._watchlist_cache = await self.db.get_all_keywords()
        self._watchlist_cache_at = now
        return self._watchlist_cache

    async def get_joined_channels(self):
        """Get list of all channels the user has joined (for channel selection UI)."""
        channels = []
        async for dialog in self.client.iter_dialogs():
            if isinstance(dialog.entity, Channel) and dialog.entity.broadcast:
                channels.append({
                    'channel_id': dialog.entity.id,
                    'channel_name': dialog.entity.title,
                    'channel_username': dialog.entity.username or '',
                })
        return channels

    async def resolve_and_join_channel(self, identifier):
        """Join a channel by username/link and return its info."""
        try:
            # Join the channel
            await self.client(JoinChannelRequest(identifier))
            # Get entity info
            entity = await self.client.get_entity(identifier)
            if isinstance(entity, Channel):
                return {
                    'channel_id': entity.id,
                    'channel_name': entity.title,
                    'channel_username': entity.username or '',
                }
            return None
        except Exception as e:
            logger.error(f"Failed to join/resolve channel {identifier}: {e}")
            raise e

    # ══════════════════════════════════════
    #  Telegram link-preview resolution
    # ══════════════════════════════════════

    def _cache_get(self, url):
        entry = self._preview_cache.get(url)
        if not entry:
            return None
        title, desc, ts = entry
        if time.time() - ts > PREVIEW_CACHE_TTL:
            self._preview_cache.pop(url, None)
            return None
        self._preview_cache.move_to_end(url)  # LRU touch
        return title, desc

    def _cache_put(self, url, title, desc):
        self._preview_cache[url] = (title, desc, time.time())
        self._preview_cache.move_to_end(url)
        while len(self._preview_cache) > PREVIEW_CACHE_SIZE:
            self._preview_cache.popitem(last=False)  # evict least-recently-used

    async def _get_deal_lock(self, deal_hash):
        """
        Return an asyncio.Lock unique to this deal hash.

        Two messages from different channels posting the same product arrive within
        milliseconds of each other. Both tasks call is_deal_seen() before either has
        saved — both see False, both alert. Locking on the hash makes the
        check + save block atomic per product, eliminating the race entirely.

        Locks are never removed — in practice there are at most a few hundred unique
        deals per day on a free tier, so memory is not a concern.
        """
        async with self._deal_locks_guard:
            if deal_hash not in self._deal_locks:
                self._deal_locks[deal_hash] = asyncio.Lock()
            return self._deal_locks[deal_hash]

    @staticmethod
    def _unwrap_media(result):
        """
        Normalise the GetWebPagePreviewRequest return value.

        Older Telegram layers return a MessageMedia directly; newer ones wrap it in a
        messages.WebPagePreview that carries the media under `.media`. Handle both so
        an SDK/layer bump doesn't silently break preview resolution again.
        """
        return getattr(result, 'media', result)

    async def _resolve_preview(self, url):
        """
        Ask Telegram's servers to render the link preview for `url`.

        Telegram has already defeated Amazon/Flipkart bot protection to build these
        previews, so this is far more reliable than scraping the page ourselves.

        Telegram answers WebPagePending the first time it sees a URL while it fetches
        the page in the background, so we re-poll a few times before giving up. (The
        previous version crashed here with NameError: asyncio was never imported, the
        bare `except` swallowed it into a debug log, and every message fell through to
        the HTML scraper — which is why preview scraping appeared not to work at all.)

        Returns:
            (title, description) or (None, None)
        """
        cached = self._cache_get(url)
        if cached:
            logger.debug(f"Preview cache hit: {url}")
            return cached

        for attempt in range(1, PREVIEW_RETRIES + 1):
            try:
                result = await self.client(GetWebPagePreviewRequest(message=url))
            except Exception as e:
                logger.warning(f"Telegram preview request failed for {url}: {e}")
                return None, None

            media = self._unwrap_media(result)

            if not isinstance(media, MessageMediaWebPage):
                logger.debug(f"No web page media for {url} ({type(media).__name__})")
                return None, None

            webpage = media.webpage

            if isinstance(webpage, WebPage):
                title = (getattr(webpage, 'title', '') or '').strip()
                desc = (getattr(webpage, 'description', '') or '').strip()
                if title or desc:
                    self._cache_put(url, title, desc)
                    # Extract a canonical product key from the URL Telegram resolved to.
                    # Telegram follows the short link for us and puts the final URL in
                    # webpage.url — so even when our own HTTP redirect resolution fails,
                    # we can still derive amazon:ASIN / flipkart:pid here and use it
                    # as the dedup identity instead of falling back to a text hash.
                    resolved_url = (getattr(webpage, 'url', '') or '').strip()
                    if resolved_url and resolved_url != url:
                        keys = pkey.keys_from_urls([resolved_url])
                        if keys:
                            self._preview_key_cache[url] = keys[0]
                            logger.debug(f"Preview key cached for {url}: {keys[0]}")
                    logger.info(f"✅ Telegram preview resolved (attempt {attempt}): '{title[:70]}'")
                    return title, desc
                logger.debug(f"Preview for {url} had no title/description")
                return None, None

            if isinstance(webpage, WebPagePending):
                # Telegram is still fetching the page — wait and ask again.
                if attempt < PREVIEW_RETRIES:
                    logger.debug(
                        f"Preview pending for {url}, retrying "
                        f"({attempt}/{PREVIEW_RETRIES})"
                    )
                    await asyncio.sleep(PREVIEW_RETRY_DELAY)
                    continue
                logger.info(f"Preview still pending after {PREVIEW_RETRIES} attempts: {url}")
                return None, None

            if isinstance(webpage, WebPageEmpty):
                logger.debug(f"Telegram returned an empty preview for {url}")
                return None, None

            return None, None

        return None, None

    @staticmethod
    def _read_native_preview(message):
        """Read the preview Telegram already attached to the message, if any."""
        media = getattr(message, 'media', None)
        if not isinstance(media, MessageMediaWebPage):
            return '', ''
        webpage = media.webpage
        if not isinstance(webpage, WebPage):
            return '', ''
        title = (getattr(webpage, 'title', '') or '').strip()
        desc = (getattr(webpage, 'description', '') or '').strip()
        return title, desc

    # ══════════════════════════════════════
    #  Product identity
    # ══════════════════════════════════════

    async def _product_keys(self, urls):
        """
        Canonical product keys for a message's URLs — the identity both bots dedup on.

        Short links have to be followed first. 'amzn.to/3xYzAbC' carries no product
        id, so two channels posting one deal under two affiliate tags look like two
        deals until the redirect is resolved and both land on the same /dp/ASIN. That
        redirect is one cached HTTP request per new short link, and a failure just
        means this message falls back to text-based dedup.
        """
        if not urls:
            return []

        resolved = []
        for url in urls[:RESOLVE_MAX_URLS]:
            if RESOLVE_SHORT_LINKS and pkey.is_shortener(url, URL_SHORTENERS):
                try:
                    resolved.append(await self.scraper.resolve_final_url(url))
                except Exception as e:
                    logger.debug(f"Could not resolve {url}: {e}")
                    resolved.append(url)
            else:
                resolved.append(url)

        keys = pkey.keys_from_urls(resolved)

        # Fallback: if HTTP redirect resolution failed to yield an ASIN/pid,
        # check the preview key cache populated by _resolve_preview. Telegram's
        # servers followed the short link for us when rendering the preview and
        # put the final product URL in WebPage.url — we extract the key there.
        if not keys:
            for url in urls[:RESOLVE_MAX_URLS]:
                cached_key = self._preview_key_cache.get(url)
                if cached_key:
                    logger.debug(f"Using preview-derived product key for {url}: {cached_key}")
                    keys = [cached_key]
                    break

        return keys

    def _spawn_mirror(self, **kwargs):
        """
        Hand a post to bot 2 without making bot 1 wait for it.

        The mirror throttles itself to stay inside Telegram's per-chat rate limit, so
        awaiting it here would add up to a second of latency to every watchlist alert
        and would serialise the two bots behind each other.
        """
        if self.mirror is None:
            return
        task = asyncio.create_task(self._mirror_one(**kwargs))
        # Hold a reference: a task with no strong reference can be garbage collected
        # mid-flight, and its exception disappears with it.
        self._mirror_tasks.add(task)
        task.add_done_callback(self._mirror_tasks.discard)

    async def _mirror_one(self, **kwargs):
        try:
            await self.mirror.handle(**kwargs)
        except Exception as e:
            logger.exception(f"Mirror failed for a message: {e}")

    # ══════════════════════════════════════
    #  Message handling
    # ══════════════════════════════════════

    async def _handle_message(self, event):
        """Process a new message from a channel."""
        # Skip if paused
        if self.paused:
            return

        # Check if message is from a monitored channel
        # Telethon event.chat_id for channels is usually -100xxxxxxxx.
        # But our database (from dialog.entity.id) stores the raw positive ID xxxxxxxx.
        chat_id = event.chat_id

        raw_id = chat_id
        if chat_id < 0:
            str_id = str(abs(chat_id))
            if str_id.startswith("100"):
                try:
                    raw_id = int(str_id[3:])
                except ValueError:
                    pass

        if chat_id not in self._monitored_channel_ids and raw_id not in self._monitored_channel_ids:
            return

        # Whichever form the channels table actually stores, so per-channel counters
        # and 👍/👎 feedback attribute to the same row the channel list shows.
        monitored_id = chat_id if chat_id in self._monitored_channel_ids else raw_id

        # Get message text (body + caption for media messages)
        text = event.message.message or ''

        # ── Preview source 1: the native preview already on the message ──
        # Free — the channel admin left link previews enabled, so Telegram's servers
        # already resolved the product page and shipped us the metadata.
        preview_title, preview_desc = self._read_native_preview(event.message)

        # Text the matcher searches: message body plus whatever the preview told us.
        search_text = text
        if preview_title:
            search_text += f"\n{preview_title}"
        if preview_desc:
            search_text += f"\n{preview_desc}"

        if not search_text.strip():
            return

        # Get channel info
        try:
            chat = await event.get_chat()
            channel_name = chat.title if hasattr(chat, 'title') else 'Unknown'
            channel_username = f"@{chat.username}" if hasattr(chat, 'username') and chat.username else channel_name
        except Exception:
            channel_name = 'Unknown'
            channel_username = 'Unknown'

        logger.info(f"📨 Scanning new message from tracked channel: {channel_name}")

        urls = extract_urls(text)
        product_keys = await self._product_keys(urls)
        price_info = self.price_extractor.extract(text)

        # ── Bot 2: the mirror gets EVERY post ──
        # Ahead of the watchlist on purpose. Bot 2's job is the opposite of bot 1's:
        # it sends everything except what you muted, so it must not be gated on a
        # keyword matching, and it must still run when the watchlist is empty.
        mirror_msg_link = (
            f"https://t.me/{channel_username[1:]}/{event.message.id}"
            if hasattr(event.message, 'id') and channel_username.startswith('@')
            else None
        )
        self._spawn_mirror(
            text=text,
            urls=urls,
            channel_id=monitored_id,
            channel_name=channel_name,
            price_str=format_price(price_info['price']) if price_info['price'] else None,
            original_price_str=(
                format_price(price_info['original_price'])
                if price_info.get('original_price') else None
            ),
            discount=price_info.get('discount') or None,
            preview_title=preview_title or None,
            product_keys=product_keys,
            message_link=mirror_msg_link,
        )

        watchlist = await self._get_watchlist()
        if not watchlist:
            return

        # ══════════════════════════════════════
        #  MATCHING PIPELINE
        # ══════════════════════════════════════

        match_result = None
        match_source = 'text'
        product_name = ''

        # ── Step 1: message text (+ native preview) ──
        match_result = self.matcher.match(search_text, watchlist)
        if match_result:
            if preview_title:
                # Prefer the real product title from the preview over the first 100
                # chars of a marketing blast — better alerts AND a far more stable
                # dedup hash.
                match_source = 'native_preview'
                product_name = preview_title[:150]
            else:
                match_source = 'text'
                product_name = clean_text(remove_emojis(text))[:100]

        # ── Step 2: no match — have Telegram render a preview for each URL ──
        if not match_result and urls:
            for url in urls[:PREVIEW_MAX_URLS]:
                title, desc = await self._resolve_preview(url)
                if not title and not desc:
                    continue
                combined = f"{title}\n{desc}".strip()
                match_result = self.matcher.match(combined, watchlist)
                if match_result:
                    match_source = 'telegram_preview_api'
                    product_name = (title or combined)[:150]
                    break

        # ── Step 3: last resort — scrape the page ourselves ──
        # Amazon/Flipkart serve CAPTCHAs to datacenter IPs, so this rarely wins;
        # set ENABLE_HTML_SCRAPER=false to skip it entirely.
        if not match_result and urls and ENABLE_HTML_SCRAPER:
            scraped_results = await self.scraper.scrape_message_urls(text)
            for scraped in scraped_results:
                match_result = self.matcher.match(scraped['title'], watchlist)
                if match_result:
                    match_source = 'link_scrape'
                    product_name = scraped['title'][:150]
                    break

        # No match found — skip
        if not match_result:
            return

        # ── Step 4: Deduplication (atomic check + save via per-deal lock) ──
        # Without the lock: two channels posting the same deal within ~1 second spawn
        # two concurrent tasks. Both call is_deal_seen() before either saves — both
        # see False — both alert. The lock makes check+save atomic per deal hash.
        deal_hash = self._generate_deal_hash(
            product_name, price_info['price'], match_result['keyword'],
            product_key=product_keys[0] if product_keys else None)

        deal_lock = await self._get_deal_lock(deal_hash)
        async with deal_lock:
            if await self.db.is_deal_seen(deal_hash):
                logger.debug(f"Duplicate deal skipped: {match_result['keyword']}")
                return

            # ── Step 5: Build message link ──
            message_link = None
            if hasattr(event.message, 'id') and channel_username.startswith('@'):
                message_link = f"https://t.me/{channel_username[1:]}/{event.message.id}"

            deal_url = urls[0] if urls else None

            # ── Step 6: Save and notify ──
            deal_info = {
                'product_key': product_keys[0] if product_keys else None,
                'product_name': product_name,
                'keyword': match_result['keyword'],
                'matched_term': match_result['matched_term'],
                'confidence': match_result['confidence'],
                'match_type': match_result['match_type'],
                'match_source': match_source,
                'price': price_info['price'],
                'original_price': price_info['original_price'],
                'discount': price_info['discount'],
                'channel_name': channel_username,
                'channel_id': monitored_id,
                'message_link': message_link,
                'deal_url': deal_url,
                'timestamp': time.time(),
                'raw_text': text,
            }

            # Save INSIDE the lock so the next task entering after us will see the
            # row and bail out at is_deal_seen() above.
            await self.db.save_deal(
                deal_hash=deal_hash,
                keyword_matched=match_result['keyword'],
                product_name=product_name,
                price=str(price_info['price']) if price_info['price'] else '',
                channel_name=channel_username,
                message_link=message_link or '',
            )

        # Send notification outside the lock — Telegram I/O can take 100-500ms and
        # there is no race to protect here once the row is committed.
        # Only count it against the channel if the alert actually went out.
        sent = await self.notifier.send_deal_alert(OWNER_ID, deal_info)
        if sent:
            try:
                await self.db.record_alert(monitored_id)
            except Exception as e:
                logger.warning(f"Could not record channel alert counter: {e}")
        logger.info(
            f"Deal matched! Keyword='{match_result['keyword']}' "
            f"Product='{product_name[:50]}' "
            f"Source={match_source} Channel={channel_username}"
        )

    def _generate_deal_hash(self, product_name, price, keyword, product_key=None):
        """
        Identity for deduplication.

        The product's own id wins whenever we have one, and the price and channel are
        deliberately left out of it. This is what stops the duplicate you actually
        see: both tracked channels post the same item within minutes, each with its
        own affiliate link and its own marketing copy, so a hash built from the
        message text differs every time and the same deal alerts twice. An ASIN does
        not differ.

        Price is excluded for the same reason — the two posts often quote it
        differently (with and without a bank offer), and a deal is the same deal at
        ₹2,899 or ₹2,999.

        Only when no link could be canonicalised does this fall back to the old
        name+price+keyword hash, which is the best available for a post whose product
        we could not identify.
        """
        if product_key:
            # Keyword intentionally excluded: the same product is the same deal
            # regardless of which watchlist keyword matched it. Including keyword here
            # caused one product to generate N hashes for N matching keywords —
            # e.g., Galaxy Buds matching both "buds" and "earphones" fired two alerts.
            return hashlib.md5(f"pk:{product_key}".encode()).hexdigest()
        clean_name = re.sub(r'[^a-zA-Z0-9]', '', product_name.lower())[:50]
        content = f"{clean_name}|{price}|{keyword}"
        return hashlib.md5(content.encode()).hexdigest()

    async def pause(self):
        """Pause monitoring."""
        self.paused = True
        logger.info("Monitoring paused")

    async def resume(self):
        """Resume monitoring."""
        self.paused = False
        logger.info("Monitoring resumed")

    def is_connected(self):
        """True when the Telethon client holds a live, authorized connection."""
        try:
            return bool(self._authorized and self.client.is_connected())
        except Exception:
            return False

    async def ensure_connected(self):
        """
        Reconnect the Telethon client if it has dropped.

        Long-running free-tier containers get their idle sockets cut; without this the
        bot kept answering commands while silently monitoring nothing.
        """
        if self.is_connected():
            return True
        if self.auth_failed:
            # Don't hammer Telegram every WATCHDOG_INTERVAL with a known-dead session.
            return False
        logger.warning("Telethon client disconnected — reconnecting...")
        try:
            await self.client.connect()
            if not await self.client.is_user_authorized():
                self._authorized = False
                self.auth_failed = True
                logger.error(
                    "Telethon reconnected but the session is no longer authorized. "
                    "Regenerate SESSION_STRING with `python generate_session.py`."
                )
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                return False
            self._authorized = True
            self.auth_failed = False
            await self.refresh_channels()
            self._register_message_handler()
            await self._warm_dialog_cache()
            logger.info("✅ Telethon client reconnected")
            return True
        except Exception as e:
            logger.error(f"Telethon reconnect failed: {e}")
            return False

    async def run(self):
        """Run the Telethon client (blocking)."""
        await self.client.run_until_disconnected()

    async def stop(self):
        """Stop the Telethon client and release its resources."""
        # Detached mirror sends first — each one may be mid-sleep inside its rate
        # limiter, and shutdown should not wait out the whole backlog.
        for task in list(self._mirror_tasks):
            task.cancel()
        if self._mirror_tasks:
            await asyncio.gather(*self._mirror_tasks, return_exceptions=True)
        self._mirror_tasks.clear()

        try:
            await self.client.disconnect()
        except Exception as e:
            logger.debug(f"Error disconnecting Telethon client: {e}")
        await self.scraper.close()
        self._preview_cache.clear()
        logger.info("Telethon client stopped")
