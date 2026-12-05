# Changelog

Why each change exists is in `claude.md`; how to deploy is in `DEPLOYMENT.md`.

## v1.6.1

**Upgraded Telethon to `1.44.0` and warmed `StringSession` dialog cache.** Older `telethon==1.36.0` threw `TypeNotFoundError` on Telegram's newer `Message` (`0x7600b9d3`) and `MessageService` (`0x7a800e0a`) constructors in `getDifference` / `_recv_loop`, disconnecting the monitor on Render. `ChannelMonitor` now also syncs dialogs into Telethon's entity/`pts` cache right after connecting under `StringSession`.

**Surfaced expired `SESSION_STRING` clearly in `/health` and `/stats`.** An unauthorized `StringSession` previously crashed on `input('Enter phone number: ')` with `EOFError` while leaving the socket connected, so `/health` and `/stats` falsely reported `Connected`. `ChannelMonitor` now checks `is_user_authorized()` first, disconnects cleanly, exposes `telethon_authorized: false`, and logs instructions to re-run `generate_session.py`.

**Hardened Telegram API networking & edge-case bugs.**
- Configured extended `HTTPXRequest` timeouts (`connect=10s`, `read=20s`, `write=20s`, `pool=5s`) and concise `NetworkError`/`TimedOut` error handlers for both bots, plus guarded `set_my_commands()` at startup.
- Added a one-shot retry on transient `NetworkError`/`TimedOut` in `Notifier.send_deal_alert` and `Mirror._throttled_send`.
- Fixed `/addchannel` toggling an already-active channel inactive (added idempotent `db.activate_channel()`), made `untrack_specific_channel()` case-insensitive across SQLite and Postgres, HTML-escaped alert `href` URLs, and fixed `"at 50% off"` being misparsed as a ₹50 deal price.

## v1.6.0

**Added a second bot — the channel mirror.** Set `BOT2_TOKEN` and everything the
tracked channels post arrives in a second chat **with link previews on**, so you can
see the product image, title and price without opening every link. A Telegram channel
shows none of that, which made browsing them useless.

The two bots are opposites, and that is the point:

- **bot 1** sends only what matches your watchlist.
- **bot 2** sends everything *except* what you muted.

Bot 2 runs off the same Telethon connection and the same tracked channels, so there
is nothing extra to configure. Leave `BOT2_TOKEN` empty and bot 1 behaves exactly as
before. Press Start on bot 2 once — Telegram won't let a bot message you otherwise.

**👎 on a mirrored post hides that product for good,** then offers words from its
title so you can mute a brand or a whole category in one more tap. `/muted` lists
everything hidden, with an undo for each.

**Fixed: the same deal from two channels alerted twice.** Both tracked channels post
the same item minutes apart, each with its own affiliate link and its own wording, so
nothing about the link or the text was stable — and the dedup hash was built from the
text. Deals are now identified by the seller's own product id (Amazon ASIN, Flipkart
pid), which is identical across channels and across affiliate tags. Short links are
followed to their destination first, since `amzn.to/xxx` carries no id at all.

**Fixed: the status screen couldn't explain an empty result.** A zero and a failed
query looked identical, and nothing said which database had been read. `/stats` now
names the storage backend and location, reports a broken metric as `⚠️ error` instead
of `0`, and when the counts really are zero it says why and what to do about it. It
also warns when storage is a local file, which is wiped on every restart on a host
with no disk — that alone reads as empty statistics *and* returning duplicates.

**Removed 👍/👎 from bot 1's alerts.** The gesture moved to bot 2, where it does more:
bot 1 only ever sends what you asked for by name, while the mirror shows everything.
Buttons on alerts already in your chat keep working.

## v1.5.0

**Commands now ask for what they need.** Tapping a command in Telegram's menu sends
it bare, and every command needing an argument answered with an error — which made
the menu useless. Send `/watch`, `/exclude`, `/testmatch` or any other with nothing
and NDT asks, then takes your next message as the answer. `/cancel` backs out.
Typing the argument inline still works exactly as before.

**Buttons instead of retyping.** `/unwatch`, `/synonyms` and `/exclude` offer your
watchlist as buttons. `/watchlist` gained per-keyword 🚫 block / 💡 synonyms / ❌
delete, and deleting re-renders the list in place instead of replacing it with a
one-line confirmation.

**Added `/menu`** — a hub reaching every screen, with a « Menu button on each one —
**and a persistent quick keyboard** (Watchlist · Deals · Channels · Report · Watch ·
Menu) under the input box. `/keyboard off` hides it.

**"Untrack all channels" now asks for confirmation.** It wiped every source in one
tap, sitting directly under the per-channel toggles.

**Fixed: a keyword or channel name with `_` or `*` broke the screen it appeared on.**
Under Telegram's legacy Markdown that is a hard 400, so `/watchlist`, `/deals` and
`/channels` failed to send rather than rendering oddly — and `LOOT_DEALS_INDIA` is an
ordinary channel name. Everything the bot sends is now HTML with `html.escape()`,
routed through one send path so the parse mode cannot drift from the renderer.

## v1.4.0

**Negative keywords.** `/watch shoes -kids -women`, or `/exclude shoes | kids, women`
on an existing keyword. A message containing a blocked term never alerts for that
keyword, even when it matches otherwise — scoped per keyword, so blocking terms on
`shoes` cannot suppress `laptop` in the same message. `/testmatch` now prints
`BLOCKED keyword: …` when a veto fired, since a suppressed alert would otherwise look
identical to one that never matched.

**👍/👎 on every alert.** One tap rates the channel the deal came from. The channel id
travels in the button itself, so rating needs nothing about the alert to have been
stored — the message's own keyboard is what stops a double vote.

**`/channelreport`, and every 8 hours automatically.** Which tracked channels are
actually earning their place: new alerts since the last report, lifetime totals, your
👍/👎, and a flag on channels that are mostly junk or have gone quiet.

Both features work from per-channel **counters** (`channel_stats`), never an alert
log — NDT keeps no history of alerts, and `matched_deals` is pruned weekly. One row
per channel, whatever the alert volume.

**Schema.** `watchlist.exclusions` and the `channel_stats` table. The column is added
by an additive migration, so an already-deployed database picks it up on next boot
with no data loss.

## v1.3.0

**`/channels` was unusable at real scale.** It listed every broadcast channel the
account had ever joined — hundreds of them, deal channels buried among news and
memes. It now lists only channels with `deal` or `sale` in the name (substrings, so
`deals` and `sales` match), configurable via `CHANNEL_NAME_FILTERS`.

Channels you already track are listed regardless of name — without that, anything
added through `/addchannel` would be hidden by the filter and impossible to untrack.

**Added** `/searchchannel <text>` — searches every joined channel by name, ignoring
the filter, so nothing is unreachable. The query survives paging and toggling.

## v1.2.0

**Keyword matching — false positives.** A watchlist of `shoes` alerted on home
products. `difflib.SequenceMatcher` scores two 5-letter words sharing 4 characters
at exactly 0.800 and the threshold was 0.75, so `homes`, `hoses` and `shows` all
matched `shoes`. Fuzzy matching is now off by default; plurals are handled exactly
by `singularise()` instead of approximately by similarity.

**Synonym expansion leaked across categories.** `/watch "air cooler"` silently
expanded to 11 terms including `split ac` — the term is listed under both `ac` and
`cooler`, and the reverse lookup pulled in every owning category. Ambiguous terms
now match only themselves.

**Non-deterministic match reporting.** `get_synonyms` returned `list(set(...))`;
Python randomises string hashing per process, so `matched_term` changed between
restarts. Now sorted longest-first, which also makes the most specific term win.

**Added** `/testmatch <text>` and `/synonyms <keyword>` — a wrong match is
indistinguishable from a right one from the outside, which is why this went
unnoticed.

**Fixed** a stale `DATA_PATH` / `SESSION_PATH` crashing the app at import.

## v1.1.0

**Postgres storage.** State lived in a SQLite file on the container, which a free
Render instance wipes on every restart — the bot came back with an empty
watchlist. Storage now sits behind a two-backend abstraction selected by
`DATABASE_URL`: Postgres when set, SQLite otherwise. The public API is identical
either way.

The pool is tuned for serverless providers that suspend an idle database: holds
nothing open, recycles idle connections, and retries connection-level failures
while the database wakes.

**Added** `check_db.py` (verify a database before deploying) and
`migrate_to_postgres.py` (carry an existing SQLite file across).

## v1.0.0

**Link previews never ran.** `channel_monitor.py` called `asyncio.sleep()` without
importing `asyncio`. Telegram answers `WebPagePending` on first sight of any URL,
so that branch was hit constantly; it raised `NameError`, a bare `except`
swallowed it into an invisible debug log, and every message fell through to the
HTML scraper — which Amazon and Flipkart answer with a CAPTCHA.

**Deploys were reaped.** The web server bound its port *after* Telethon login, so
Render's port scan timed out. It now binds first, in ~30ms.

**Memory grew without bound.** A new SQLite connection (and thread) per call with
the watchlist re-read on every message; `cleanup_old_deals()` was never called by
anything; the scrape cache only evicted expired entries; a new
`aiohttp.ClientSession` per URL.

**Python 3.14 crash.** Render ignores `runtime.txt`, so it ran 3.14 where
python-telegram-bot 21.x fails on `asyncio.get_event_loop()`. Pinned via
`.python-version`.

**Added** `test_pipeline.py` — offline, no credentials or network.
