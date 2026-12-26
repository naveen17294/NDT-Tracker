"""
Bot 2 — the channel mirror.

Bot 1 is a filter: it sends only what matches your watchlist. Bot 2 is the inverse,
a feed that sends everything from the same tracked channels EXCEPT what you have
muted. Between them you get the deals you asked for by name, and the chance to see
the ones you didn't know to ask for.

Why it exists at all: a Telegram channel is a poor place to shop. Posts arrive as
walls of emoji with a bare shortened link, no preview card, and no way to tell a
₹400 phone case from a ₹40,000 phone without opening every one. The mirror re-sends
each post into a private chat with the link preview forced ON and pinned to the
product URL, so the image, title and price render inline. That is the entire reason
for bot 2, which is why the preview is not configurable.

Three things keep the feed from becoming noise:

* Mutes. 👎 on a post mutes that product by canonical key (so it stays muted when a
  channel reposts it under a new affiliate tag), then offers words from its title to
  mute a whole brand or category in one more tap.
* Cross-channel dedup. Both tracked channels post the same product minutes apart.
  Keying on the product identity rather than the link or the text means you see it
  once — see product_key.py for why the link itself cannot do this job.
* Rate limiting. Telegram starts refusing at roughly one message per second to a
  single chat, and a deal channel can burst well past that.
"""

import asyncio
import hashlib
import html
import logging
import re
import time
from collections import OrderedDict
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import NetworkError, TimedOut

from config import (
    MIRROR_MAX_TEXT,
    MIRROR_REQUIRE_LINK,
    MIRROR_SEND_INTERVAL,
    WATCHLIST_CACHE_TTL,
)
from utils import truncate

logger = logging.getLogger(__name__)

# Bot API 7.0 / python-telegram-bot 21 let a message say WHICH url to preview. That
# matters here: without it Telegram previews the first link in the message, which is
# not necessarily the product. Older installs fall back to plain preview-on.
try:
    from telegram import LinkPreviewOptions
    _HAS_PREVIEW_OPTIONS = True
except ImportError:  # pragma: no cover - depends on the installed PTB version
    LinkPreviewOptions = None
    _HAS_PREVIEW_OPTIONS = False

# Words never worth offering as a mute candidate — they would silence everything.
_STOPWORDS = {
    'the', 'and', 'for', 'with', 'from', 'this', 'that', 'you', 'your', 'all',
    'new', 'now', 'off', 'out', 'get', 'buy', 'best', 'only', 'just', 'deal',
    'deals', 'loot', 'sale', 'price', 'offer', 'offers', 'free', 'link', 'click',
    'here', 'today', 'limited', 'stock', 'live', 'lowest', 'ever', 'big', 'flat',
    'upto', 'rs', 'inr', 'mrp', 'discount', 'coupon', 'apply', 'use', 'code',
    'shop', 'online', 'india', 'amazon', 'flipkart', 'myntra', 'ajio', 'meesho',
    'https', 'http', 'www', 'com', 'more', 'per', 'pack', 'set', 'combo',
    'via', 'min', 'percent', 'open', 'product',
}

# Words ignored when checking if a body line just repeats the headline + price.
_REDUNDANT_FILLER = {
    'at', 'for', 'just', 'only', 'now', 'rs', 'inr', 'mrp', 'was', 'price',
    'deal', 'offer', 'off', 'percent', 'on', 'the', 'a', 'an', 'in', 'to',
    'from', 'via', 'buy', 'get', 'live', 'here', 'link', 'check',
}

_WORD = re.compile(r'[a-z][a-z0-9]{2,}')
_TOKEN = re.compile(r'[a-z0-9]+')
_URL_RE = re.compile(r'https?://[^\s<>"]+', re.IGNORECASE)
_PERCENT_WORDS_RE = re.compile(r'\b(\d{1,2})\s+percent\s+off\b', re.IGNORECASE)
_EXCESS_BANG_RE = re.compile(r'!{2,}')
_EXCESS_Q_RE = re.compile(r'\?{2,}')
_TRAILING_MRP_RE = re.compile(
    r'\s*\(\s*(?:MRP|M\.R\.P\.?|was|orig(?:inal)?)\s*[:.]?\s*(?:₹|rs\.?|inr)?\s*[\d,]+(?:\.\d{1,2})?[^)]*\)\s*[!.]*\s*$',
    re.IGNORECASE,
)
_TRAILING_PRICE_RE = re.compile(
    r'\s*(?:[|\-–—:,]\s*)?(?:\b(?:at|for|just|only|now|price)\b\s*)?'
    r'(?:₹|rs\.?|inr)\s*[\d,]+(?:\.\d{1,2})?\s*[!.]*\s*$',
    re.IGNORECASE,
)

# Common Indian e-commerce domains & shorteners -> crisp display label.
# Order matters where substrings overlap.
_STORE_LABELS = (
    ('amzn-to.', 'Amazon'),
    ('amzn.to', 'Amazon'),
    ('amazon.', 'Amazon'),
    ('fkrt.', 'Flipkart'),
    ('flipkart.', 'Flipkart'),
    ('ajiio.', 'Ajio'),
    ('ajio.', 'Ajio'),
    ('myntr.', 'Myntra'),
    ('myntra.', 'Myntra'),
    ('meesho.', 'Meesho'),
    ('nykaa.', 'Nykaa'),
    ('tatacliq.', 'Tata CLiQ'),
    ('croma.', 'Croma'),
    ('reliancedigital.', 'Reliance'),
    ('jiomart.', 'JioMart'),
    ('snapdeal.', 'Snapdeal'),
    ('firstcry.', 'FirstCry'),
    ('bigbasket.', 'BigBasket'),
    ('boat-lifestyle.', 'boAt'),
    ('gonoise.', 'Noise'),
    ('samsung.', 'Samsung'),
    ('apple.', 'Apple'),
    ('oneplus.', 'OnePlus'),
    ('adidas.', 'Adidas'),
    ('nike.', 'Nike'),
    ('puma.', 'Puma'),
    ('lifestylestores.', 'Lifestyle'),
    ('shoppersstop.', 'Shoppers Stop'),
    ('pepperfry.', 'Pepperfry'),
    ('decathlon.', 'Decathlon'),
    ('swiggy.', 'Swiggy'),
    ('zomato.', 'Zomato'),
    ('blinkit.', 'Blinkit'),
    ('zepto', 'Zepto'),
)

# Headline words softened from screaming ALL CAPS while preserving brand acronyms.
_SOFTEN_CAPS = {
    'SALE': 'Sale',
    'DEAL': 'Deal',
    'DEALS': 'Deals',
    'BRANDS': 'Brands',
    'OFFER': 'Offer',
    'OFFERS': 'Offers',
    'LOOT': 'Loot',
    'LIVE': 'Live',
    'NOW': 'Now',
    'ON': 'on',
    'AT': 'at',
    'FOR': 'for',
    'OF': 'of',
    'IN': 'in',
    'TO': 'to',
    'MIN': 'Min',
    'MAX': 'Max',
    'FLAT': 'Flat',
    'UPTO': 'Upto',
    'OFF': 'Off',
    'ONLY': 'Only',
    'BEST': 'Best',
    'MEGA': 'Mega',
    'SUPER': 'Super',
    'HURRY': 'Hurry',
    'LIMITED': 'Limited',
    'STOCK': 'Stock',
}

_HEADER_HINTS = (
    '|', 'sale', 'deals', 'deal', 'brands', 'offers', 'offer', 'loot',
    'festival', 'collection', 'picks', 'drop', 'drops', 'live', 'min ',
)

# Telegram caps callback_data at 64 bytes. Everything below is built to fit, and
# _fits() is the guard for the cases that cannot be predicted (a long generic URL
# key, an unusually long word).
_CALLBACK_LIMIT = 64
_VISIBLE_OFFERS = 6
_BLOCKQUOTE_EXPAND_CHARS = 220
_BLOCKQUOTE_EXPAND_LINES = 4
_TELEGRAM_SAFE_LIMIT = 3900


def _fits(data):
    return len(data.encode('utf-8')) <= _CALLBACK_LIMIT


def store_from_url(url):
    """Return a clean store name for a product URL, or 'Deal' when unknown."""
    if not url:
        return 'Deal'
    try:
        host = (urlparse(url).netloc or '').lower()
    except Exception:
        return 'Deal'
    for prefix in ('www.', 'm.', 'dl.'):
        if host.startswith(prefix):
            host = host[len(prefix):]
    for pattern, label in _STORE_LABELS:
        if pattern in host:
            return label
    return 'Deal'


def _normalize_copy(text):
    """Calm noisy marketing punctuation and verbose percent phrasing."""
    if not text:
        return ''
    cleaned = _PERCENT_WORDS_RE.sub(r'\1% Off', text)
    cleaned = _EXCESS_BANG_RE.sub('', cleaned)
    cleaned = _EXCESS_Q_RE.sub('?', cleaned)
    return cleaned


def _clean_headline(raw):
    """Turn a noisy channel header into a crisp, minimal title."""
    if not raw:
        return ''
    text = _normalize_copy(raw)
    text = re.sub(r'\s*\|\s*', ' · ', text)
    text = re.sub(r'\s+', ' ', text).strip(' \t\r\n·-:—–')
    words = text.split(' ')
    softened = []
    for idx, word in enumerate(words):
        stripped = word.strip('.,!?;:')
        if stripped in _SOFTEN_CAPS:
            replacement = _SOFTEN_CAPS[stripped]
            # Keep first word capitalized (e.g. "On" instead of "on").
            if idx == 0 and replacement[0].islower():
                replacement = replacement.capitalize()
            softened.append(word.replace(stripped, replacement, 1))
        else:
            softened.append(word)
    result = ' '.join(softened).strip()
    return truncate(result, 90)


def _strip_urls(text):
    return _URL_RE.sub('', text or '')


def _clean_label(raw):
    text = _normalize_copy(raw)
    text = re.sub(r'\s+', ' ', text).strip(' \t\r\n:-–—|,')
    return text


def _is_header_candidate(line):
    lower = line.lower()
    if len(line) > 80 or line.rstrip().endswith(':'):
        return False
    return any(hint in lower for hint in _HEADER_HINTS)


def _parse_link_list(text):
    """
    Detect multi-link promo posts (like Ajio brand-sale lists) and structure them.

    Returns (headline, items) where items is a list of (label, detail, url).
    Returns (None, []) when the message does not look like a multi-link list.
    """
    if not text:
        return None, []

    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty:
        return None, []

    items = []
    buffer = []
    headline = None

    for line in non_empty:
        found = _URL_RE.findall(line)
        if not found:
            buffer.append(line)
            continue

        # Handle inline text + URL on the same line (e.g. "Nike 50% off https://...")
        inline_text = _clean_label(_strip_urls(line))
        # Deduplicate repeated URLs inside the same line while preserving order.
        if len(found) == 1:
            url = found[0].rstrip('.,);]')
            segment = list(buffer)
            buffer.clear()

            if not items and len(segment) >= 2 and _is_header_candidate(segment[0]):
                headline = _clean_headline(segment.pop(0))

            if inline_text:
                segment.append(inline_text)

            cleaned_parts = [_clean_label(p) for p in segment]
            cleaned_parts = [p for p in cleaned_parts if p]

            if not cleaned_parts:
                items.append((store_from_url(url), '', url))
            elif len(cleaned_parts) == 1:
                items.append((cleaned_parts[0], '', url))
            else:
                items.append((cleaned_parts[0], ' · '.join(cleaned_parts[1:]), url))
        else:
            # Multiple URLs packed on one line — flush buffer as headline if unused.
            if not items and buffer and headline is None:
                headline = _clean_headline(buffer[0])
            buffer.clear()
            for raw_url in found:
                url = raw_url.rstrip('.,);]')
                items.append((store_from_url(url), '', url))

    # Avoid misclassifying a post with only one link or mostly unlabeled links.
    if len(items) < 2:
        return None, []

    meaningful = sum(1 for label, detail, _ in items if label and label != 'Deal')
    if meaningful < 2:
        return None, []

    # If the very first item absorbed the headline implicitly, keep headline clean.
    if not headline and items and items[0][1] and _is_header_candidate(items[0][0]):
        first_label, first_detail, first_url = items[0]
        parts = [p.strip() for p in first_detail.split(' · ') if p.strip()]
        if len(parts) >= 2:
            headline = _clean_headline(first_label)
            items[0] = (parts[0], ' · '.join(parts[1:]), first_url)

    return headline, items


def _tokenize(text):
    return {t for t in _TOKEN.findall((text or '').lower()) if len(t) >= 2}


def _derive_headline(text, preview_title, store):
    """Pick the cleanest single-line headline for a single-product post."""
    if preview_title:
        return _clean_headline(preview_title)
    for raw_line in (text or '').splitlines():
        stripped = _strip_urls(raw_line).strip()
        if not stripped:
            continue
        without_price = stripped
        for _ in range(3):
            updated = _TRAILING_MRP_RE.sub('', without_price)
            updated = _TRAILING_PRICE_RE.sub('', updated).strip()
            if updated == without_price:
                break
            without_price = updated
        candidate = _clean_headline(without_price or stripped)
        if candidate:
            return candidate
    return f'{store} Deal' if store and store != 'Deal' else 'View Deal'


def _extract_extra_body(text, headline, price_str=None, original_price_str=None,
                        discount=None):
    """
    Keep only lines that add real info beyond the headline, price, and raw URLs.

    Channel posts routinely repeat "<Product Title> at ₹4,593\\nhttps://amzn-to.in/x".
    When the preview card, headline, and price badge already show that, repeating it
    makes the feed noisy. Coupon codes, bank offers, and specs survive intact.
    """
    if not text:
        return ''

    known_tokens = _tokenize(' '.join(filter(None, [
        headline, price_str, original_price_str, discount,
    ]))) | _REDUNDANT_FILLER
    # Also include comma-stripped numbers from prices (e.g. '4593' for '₹4,593').
    for p in (price_str, original_price_str):
        if p:
            digits = re.sub(r'[^\d]', '', p)
            if digits:
                known_tokens.add(digits)

    kept_lines = []
    for raw_line in text.splitlines():
        line = _strip_urls(raw_line)
        line = _normalize_copy(line)
        line = re.sub(r'[ \t]+', ' ', line).strip()
        if not line:
            if kept_lines and kept_lines[-1] != '':
                kept_lines.append('')
            continue

        # Normalize comma-separated numbers inside the line so '4,593' matches '4593'.
        comparable = re.sub(r'(\d),(\d)', r'\1\2', line)
        tokens = _tokenize(comparable)
        if not tokens:
            continue
        novel = tokens - known_tokens
        overlap_ratio = 1.0 - (len(novel) / len(tokens))
        if overlap_ratio >= 0.85 and len(novel) <= 1:
            continue
        kept_lines.append(line)

    while kept_lines and kept_lines[-1] == '':
        kept_lines.pop()
    while kept_lines and kept_lines[0] == '':
        kept_lines.pop(0)

    body = '\n'.join(kept_lines)
    if len(body) > MIRROR_MAX_TEXT:
        body = truncate(body, MIRROR_MAX_TEXT)
    return body


def _format_blockquote(text):
    """Wrap extra details in a compact or expandable Telegram blockquote."""
    if not text:
        return ''
    escaped = html.escape(text)
    line_count = text.count('\n') + 1
    if len(text) > _BLOCKQUOTE_EXPAND_CHARS or line_count > _BLOCKQUOTE_EXPAND_LINES:
        return f'<blockquote expandable>{escaped}</blockquote>'
    return f'<blockquote>{escaped}</blockquote>'


def mute_word_candidates(title, limit=4):
    """
    Words from a product title worth offering as a category mute.

    Deliberately dumb — lowercase alphanumeric words, stopwords and marketing filler
    removed, first occurrence order kept because a product title leads with its
    brand and model. No stemming: muting 'saree' should not silently also mute
    'sarees', because the user picked a specific word and deserves to get it.
    """
    if not title:
        return []
    seen = []
    for word in _WORD.findall(title.lower()):
        if word in _STOPWORDS or len(word) > 24:
            continue
        if word not in seen:
            seen.append(word)
        if len(seen) >= limit:
            break
    return seen


class Mirror:
    """
    Formats and sends the mirror feed through bot 2.

    Holds no reference to bot 1. The only things shared with the rest of the process
    are the database and the Telethon monitor's LinkScraper (for resolving short
    links), so a failure in here can slow the mirror down but cannot stop alerts.
    """

    def __init__(self, bot, db, owner_id, scraper=None):
        self.bot = bot                  # telegram.Bot built on BOT2_TOKEN
        self.db = db
        self.owner_id = owner_id
        self.scraper = scraper
        self.paused = False

        # Muted words are consulted on every mirrored post, so they are cached the
        # same way the watchlist is.
        self._terms = None
        self._terms_at = 0.0
        self._term_patterns = {}

        # Serialises sends and spaces them out; Telegram 429s a burst to one chat.
        self._send_lock = asyncio.Lock()
        self._last_send = 0.0

        # Canonical keys too long for callback_data, parked under a short token.
        # Bounded and in-memory on purpose: this is a convenience for buttons that
        # are about to be tapped, not a record of what was sent. A token lost to a
        # restart degrades to "mute a word instead", which the message still offers.
        self._tokens = OrderedDict()

        self.sent = 0
        self.skipped_muted = 0
        self.skipped_duplicate = 0

    # ══════════════════════════════════════
    #  Mute list
    # ══════════════════════════════════════

    def invalidate_mutes(self):
        """Drop the cached mute list so the next post re-reads it."""
        self._terms = None
        self._terms_at = 0.0

    async def muted_terms(self):
        now = time.time()
        if self._terms is not None and (now - self._terms_at) < WATCHLIST_CACHE_TTL:
            return self._terms
        try:
            self._terms = await self.db.get_muted_terms()
        except Exception as e:
            # A mute list we cannot read must not stop the feed; it fails open.
            logger.error(f"Could not read muted terms: {e}")
            self._terms = self._terms or []
        self._terms_at = now
        return self._terms

    def _pattern(self, term):
        pattern = self._term_patterns.get(term)
        if pattern is None:
            # Whole words only, so muting 'tv' cannot silence 'tvs' or 'advert'.
            pattern = re.compile(r'(?<!\w)' + re.escape(term) + r'(?!\w)',
                                 re.IGNORECASE)
            self._term_patterns[term] = pattern
        return pattern

    async def muted_by_term(self, text):
        """The first muted word found in the text, or None."""
        if not text:
            return None
        for term in await self.muted_terms():
            if self._pattern(term).search(text):
                return term
        return None

    # ══════════════════════════════════════
    #  Buttons
    # ══════════════════════════════════════

    def _token_for(self, product_key, channel_id=0):
        """
        Short handle for a product key that will not fit in callback_data.

        Returns the key itself when it fits, which covers every real product id
        (`amazon:B0CX23V2ZK` is 18 bytes) and means those buttons keep working after
        a restart. Only long generic URL keys need the token map.

        The budget check includes the channel id, because the 👎 button carries both
        — it mutes the product AND counts against the channel it came from.
        """
        if _fits(f'mm_d_{channel_id}_{product_key}'):
            return product_key
        token = 't' + hashlib.md5(product_key.encode()).hexdigest()[:12]
        self._tokens[token] = product_key
        self._tokens.move_to_end(token)
        while len(self._tokens) > 2000:
            self._tokens.popitem(last=False)
        return token

    def resolve_token(self, token):
        """Product key for a token from callback data. None if it has been lost."""
        if not token:
            return None
        if token in self._tokens:
            self._tokens.move_to_end(token)
            return self._tokens[token]
        # Not a token at all — the key was short enough to travel intact.
        if not token.startswith('t') or ':' in token:
            return token
        return None

    def keyboard(self, product_key, channel_id, product_url=None):
        """
        Compact single-row action bar: [ ↗ Store ] [ 👍 ] [ 👎 ].

        Both feedback buttons carry the channel id so a vote can be credited to the
        channel without storing anything about the post; 👎 carries the product
        identity as well, because it has to mute the item too. bot.py's mirror_button
        parses 'mm_d_<channel_id>_<handle>' — keep the two in step.
        """
        row = []
        if product_url and product_url.startswith(('http://', 'https://')):
            store = store_from_url(product_url)
            row.append(InlineKeyboardButton(f'↗ {store}', url=product_url))

        # 0 stands in for "channel unknown", and the handler skips the channel vote
        # rather than inventing a counter row for a channel that does not exist.
        channel = 0 if channel_id is None else channel_id

        if channel_id is not None:
            row.append(InlineKeyboardButton('👍', callback_data=f'mm_u_{channel}'))
        if product_key:
            handle = self._token_for(product_key, channel)
            data = f'mm_d_{channel}_{handle}'
            if _fits(data):
                row.append(InlineKeyboardButton('👎', callback_data=data))
        if not row:
            return None
        return InlineKeyboardMarkup([row])

    def word_keyboard(self, title):
        """
        Offered after a 👎 — one tap per word to mute a whole brand or category.

        This is the second half of "mute the product, then optionally mute a word":
        the product is already muted by the time these appear, so every button here
        is additive and skipping them is a valid answer.
        """
        buttons = []
        for word in mute_word_candidates(title):
            data = f'mw_{word}'
            if _fits(data):
                buttons.append(InlineKeyboardButton(f'🔇 {word}', callback_data=data))
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([InlineKeyboardButton('✓ Only this item', callback_data='mm_done')])
        return InlineKeyboardMarkup(rows)

    # ══════════════════════════════════════
    #  Formatting
    # ══════════════════════════════════════

    @staticmethod
    def _format_price_strip(price_str=None, original_price_str=None, discount=None):
        """Build a crisp price / strikethrough MRP / discount pill line."""
        parts = []
        if price_str:
            parts.append(f'<b>{html.escape(price_str)}</b>')
        if original_price_str and original_price_str != price_str:
            parts.append(f'<s>{html.escape(original_price_str)}</s>')
        if discount:
            parts.append(f'<code>{html.escape(discount.upper())}</code>')
        return '  '.join(parts)

    @staticmethod
    def _format_offer_line(label, detail, url):
        safe_url = html.escape(url, quote=True)
        safe_label = html.escape(truncate(label, 70))
        if detail:
            return f'• <a href="{safe_url}">{safe_label}</a> — <b>{html.escape(truncate(detail, 50))}</b>'
        return f'• <a href="{safe_url}">{safe_label}</a>'

    def _format_footer(self, channel_name, store=None, offer_count=0, headline=''):
        meta = []
        if store and store != 'Deal':
            hl_lower = (headline or '').lower()
            ch_lower = (channel_name or '').lower()
            if store.lower() not in hl_lower and store.lower() not in ch_lower:
                meta.append(html.escape(store))
        if channel_name:
            meta.append(html.escape(channel_name))
        if offer_count >= 2:
            meta.append(f'{offer_count} offers')
        return f'<i>{" · ".join(meta)}</i>' if meta else ''

    def format_post(self, text, channel_name, product_url, price_str=None,
                    preview_title=None, original_price_str=None, discount=None,
                    message_link=None):
        """
        Render an NDT-styled Telegram HTML card for the mirror feed.

        Matches bot 1's visual system (`⚡ N D T`, `💠` title, `<blockquote>`,
        `💎` price, `📡 Node:`, `🔗 Access Payload`, `💬 View Source`) while
        keeping multi-link blasts clean with inline-linked bullets and no bare
        shortlink clutter.
        """
        store = store_from_url(product_url)
        headline_raw, items = _parse_link_list(text)

        # ── Header (matches NDT bot 1) ──
        lines = ['⚡ <b>N D T   M I R R O R</b> ⚡\n']

        # ── Layout 1: Multi-link brand / collection sale ──
        if len(items) >= 2:
            primary_url = product_url or items[0][2]
            headline = headline_raw or _clean_headline(preview_title) or (
                f'{store} Offers' if store != 'Deal' else 'Featured Offers'
            )
            lines.append(
                f'💠 <b><a href="{html.escape(primary_url, quote=True)}">{html.escape(headline)}</a></b>'
            )

            offer_lines = [
                self._format_offer_line(lbl, det, url)
                for lbl, det, url in items
            ]
            joined_offers = '\n'.join(offer_lines)
            if len(items) > _VISIBLE_OFFERS or len(joined_offers) > _BLOCKQUOTE_EXPAND_CHARS:
                lines.append(f'<blockquote expandable>{joined_offers}</blockquote>\n')
            else:
                lines.append(f'<blockquote>{joined_offers}</blockquote>\n')

            lines.append(f'💎 <i>{len(items)} offers — check links</i>')
            node = self._format_node(channel_name, store=store, headline=headline)
            if node:
                lines.append(f'📡 Node: {node}\n')
            else:
                lines.append('')

            lines.append(f'🔗 <a href="{html.escape(primary_url, quote=True)}">Access Payload</a>')
            if message_link:
                lines.append(f'💬 <a href="{html.escape(message_link, quote=True)}">View Source</a>')

            rendered = '\n'.join(lines)
            if len(rendered) > _TELEGRAM_SAFE_LIMIT:
                trimmed = '\n'.join(offer_lines[:_VISIBLE_OFFERS])
                lines[2] = f'<blockquote>{trimmed}</blockquote>\n'
                rendered = '\n'.join(lines)
            return rendered

        # ── Layout 2: Single-product deal (or linkless fallback) ──
        headline = _derive_headline(text, preview_title, store)
        if product_url:
            lines.append(
                f'💠 <b><a href="{html.escape(product_url, quote=True)}">{html.escape(headline)}</a></b>'
            )
        else:
            lines.append(f'💠 <b>{html.escape(headline)}</b>')

        extra_body = _extract_extra_body(
            text, headline,
            price_str=price_str,
            original_price_str=original_price_str,
            discount=discount,
        )
        if extra_body:
            lines.append(_format_blockquote(extra_body) + '\n')
        else:
            lines.append('')

        # Price section (mirrors notifier.py)
        if price_str:
            safe_price = html.escape(price_str)
            has_mrp = bool(original_price_str and original_price_str != price_str)
            if has_mrp and discount:
                lines.append(
                    f'💎 <b>{safe_price}</b> '
                    f'(MRP {html.escape(original_price_str)} — {html.escape(discount)})'
                )
            elif has_mrp:
                lines.append(f'💎 <b>{safe_price}</b> (MRP {html.escape(original_price_str)})')
            else:
                lines.append(f'💎 <b>{safe_price}</b>')
        else:
            lines.append('💎 <i>Price encrypted — check link</i>')

        node = self._format_node(channel_name, store=store, headline=headline)
        if node:
            lines.append(f'📡 Node: {node}\n')
        else:
            lines.append('')

        if product_url:
            lines.append(f'🔗 <a href="{html.escape(product_url, quote=True)}">Access Payload</a>')
        if message_link:
            lines.append(f'💬 <a href="{html.escape(message_link, quote=True)}">View Source</a>')

        return '\n'.join(lines).rstrip()

    @staticmethod
    def _format_node(channel_name, store=None, headline=''):
        parts = []
        if channel_name:
            parts.append(html.escape(channel_name))
        if store and store != 'Deal':
            ch_lower = (channel_name or '').lower()
            hl_lower = (headline or '').lower()
            if store.lower() not in ch_lower and store.lower() not in hl_lower:
                parts.append(html.escape(store))
        return ' · '.join(parts)

    # ══════════════════════════════════════
    #  Sending
    # ══════════════════════════════════════

    async def _throttled_send(self, **kwargs):
        """One send at a time, spaced by MIRROR_SEND_INTERVAL, with one 429 or network retry."""
        async with self._send_lock:
            gap = time.time() - self._last_send
            if gap < MIRROR_SEND_INTERVAL:
                await asyncio.sleep(MIRROR_SEND_INTERVAL - gap)
            try:
                result = await self.bot.send_message(**kwargs)
            except Exception as e:
                retry_after = getattr(e, 'retry_after', None)
                if retry_after is not None:
                    # Telegram told us exactly how long to wait; obeying it once is
                    # cheaper than dropping the post.
                    logger.warning(f"Mirror rate-limited, waiting {retry_after}s")
                    await asyncio.sleep(float(retry_after) + 0.5)
                    result = await self.bot.send_message(**kwargs)
                elif isinstance(e, (NetworkError, TimedOut)):
                    logger.warning(f"Mirror transient network error, retrying once: {e}")
                    await asyncio.sleep(1.0)
                    result = await self.bot.send_message(**kwargs)
                else:
                    raise
            self._last_send = time.time()
            return result

    def _preview_kwargs(self, product_url):
        """
        Force the preview, and force it to be the PRODUCT's preview.

        Without an explicit url Telegram previews the first link in the message,
        which can be the source-channel link or a coupon page. With no
        LinkPreviewOptions available at all, fall back to plain preview-on and rely
        on the product link leading the message.
        """
        if _HAS_PREVIEW_OPTIONS and product_url:
            return {'link_preview_options': LinkPreviewOptions(
                is_disabled=False, url=product_url, prefer_large_media=True,
                show_above_text=True)}
        if _HAS_PREVIEW_OPTIONS:
            return {'link_preview_options': LinkPreviewOptions(is_disabled=False)}
        return {'disable_web_page_preview': False}

    async def handle(self, text, urls, channel_id, channel_name,
                     price_str=None, preview_title=None, product_keys=None,
                     original_price_str=None, discount=None, message_link=None):
        """
        Mirror one channel post. Returns True only when a message actually went out.

        Order matters: the cheap local checks run before anything touches the
        database, and the dedup row is only written after a successful send, so a
        failed send does not silently suppress the next copy of the post.
        """
        if self.paused:
            return False

        urls = list(urls or [])
        if MIRROR_REQUIRE_LINK and not urls:
            return False

        body_for_matching = '\n'.join(filter(None, [text, preview_title]))

        muted_term = await self.muted_by_term(body_for_matching)
        if muted_term:
            self.skipped_muted += 1
            logger.info(f"🔇 Mirror skipped (muted word '{muted_term}')")
            return False

        keys = list(product_keys or [])
        if keys:
            try:
                if await self.db.muted_product_keys(keys):
                    self.skipped_muted += 1
                    logger.info("🔇 Mirror skipped (muted product)")
                    return False
            except Exception as e:
                logger.error(f"Could not check muted products: {e}")

        # Identity for dedup: the product if we could name it, otherwise the post's
        # own text. Falling back to a text hash keeps two channels posting the same
        # blast from both getting through, which is the common case for a post whose
        # link we could not canonicalise.
        dedup_key = keys[0] if keys else 'txt:' + hashlib.md5(
            (body_for_matching or '').strip().lower().encode()).hexdigest()

        try:
            if await self.db.is_mirror_seen(dedup_key):
                self.skipped_duplicate += 1
                logger.info(f"🚫 Mirror skipped duplicate: {dedup_key[:40]}")
                return False
        except Exception as e:
            logger.error(f"Could not check mirror dedup: {e}")

        product_url = urls[0] if urls else None
        message = self.format_post(
            text, channel_name, product_url, price_str, preview_title,
            original_price_str=original_price_str, discount=discount,
            message_link=message_link,
        )
        if not message:
            return False

        try:
            await self._throttled_send(
                chat_id=self.owner_id,
                text=message,
                parse_mode='HTML',
                reply_markup=self.keyboard(
                    keys[0] if keys else None, channel_id, product_url=product_url,
                ),
                **self._preview_kwargs(product_url),
            )
        except Exception as e:
            logger.error(f"Mirror send failed: {e}")
            return False

        self.sent += 1
        try:
            await self.db.mark_mirror_seen(dedup_key)
        except Exception as e:
            logger.warning(f"Could not record mirror dedup key: {e}")
        return True
